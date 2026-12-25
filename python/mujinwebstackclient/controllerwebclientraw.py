# -*- coding: utf-8 -*-
# Copyright (C) 2013-2015 MUJIN Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import base64
import msgspec
import os
import ssl
import requests
import threading
import traceback
import ujson
import uuid
import copy
import collections.abc
import websockets
from requests import auth as requests_auth
from requests import adapters as requests_adapters
from typing import Optional, Callable, Dict, Any, Union, List, Tuple
from urllib.parse import urlparse
from urllib3.fields import RequestField
from urllib3.filepost import choose_boundary

import websockets.asyncio
import websockets.asyncio.client
import websockets.exceptions

# numpy is not a dependency of this client, but callers routinely pass numpy values in request bodies
try:
    import numpy
except ImportError:
    numpy = None

from . import _
from . import APIServerError, WebstackClientError, ControllerGraphClientException
from .unixsocketadapter import UnixSocketAdapter

import logging

logging.getLogger('websockets').setLevel(logging.WARNING)
log = logging.getLogger(__name__)

# Close code webstack sends on the graphql websocket when it does not accept the connection's credentials
_webSocketUnauthorizedCloseCode = 4401

# Field data types that the requests library treats as already being in-memory.
# Anything else needs to fall back to the slow path
_IN_MEMORY_FIELD_DATA_TYPES = (bytes, bytearray, str)


class JSONWebTokenAuth(requests_auth.AuthBase):
    """Attaches JWT Bearer Authentication to a given Request object. Use basic authentication if token is not available."""

    _username = None  # controller username
    _password = None  # controller password
    _jsonWebToken = None  # json web token
    _encodedUsernamePassword: str  # Encoded Mujin controller's username and password

    def __init__(self, username, password):
        self._username = username
        self._password = password
        usernamePassword = '%s:%s' % (username, password)
        self._encodedUsernamePassword = base64.b64encode(usernamePassword.encode('utf-8')).decode('ascii')

    def __eq__(self, other):
        return all(
            [
                self._username == getattr(other, '_username', None),
                self._password == getattr(other, '_password', None),
                self._jsonWebToken == getattr(other, '_jsonWebToken', None),
            ],
        )

    def __ne__(self, other):
        return not self == other

    def _SetJSONWebToken(self, response, *args, **kwargs):
        # switch to JWT authentication
        self._jsonWebToken = response.cookies.get('jwttoken')

    def GetJSONWebToken(self) -> Optional[str]:
        return self._jsonWebToken

    def ClearJSONWebToken(self, rejectedJSONWebToken: str) -> bool:
        """Drops the cached token so that the next request authenticates with basic auth and receives a new one.

        The token is only dropped if it is still the one the server rejected,
        so that a token renewed in the meantime by a concurrent request is kept.

        Returns:
            True if the cached token was dropped.
        """
        if self._jsonWebToken != rejectedJSONWebToken:
            return False
        self._jsonWebToken = None
        return True

    def GetAuthorizationHeader(self) -> str:
        # read once, another thread may clear the token at any time
        jsonWebToken = self._jsonWebToken
        if jsonWebToken is None:
            return 'Basic %s' % self._encodedUsernamePassword
        else:
            return 'Bearer %s' % jsonWebToken

    def __call__(self, request):
        jsonWebToken = self._jsonWebToken
        if jsonWebToken is not None:
            request.headers['Authorization'] = 'Bearer %s' % jsonWebToken
        else:
            requests_auth.HTTPBasicAuth(self._username, self._password)(request)
            request.register_hook('response', self._SetJSONWebToken)
        return request


class Subscription(object):
    """Subscription that contains the unique subscription id for every subscription."""

    _subscriptionId: str  # subscription id
    _subscriptionCallbackFunction: Callable[[Optional[ControllerGraphClientException], Optional[dict]], None]  # subscription callback function

    def __init__(self, subscriptionId: str, callbackFunction: Callable[[Optional[ControllerGraphClientException], Optional[dict]], None]):
        self._subscriptionId = subscriptionId
        self._subscriptionCallbackFunction = callbackFunction

    def GetSubscriptionID(self) -> str:
        return self._subscriptionId

    def GetSubscriptionCallbackFunction(self) -> Callable[[Optional[ControllerGraphClientException], Optional[dict]], None]:
        return self._subscriptionCallbackFunction

    def __repr__(self):
        return '<Subscription(%r, %r)>' % (self._subscriptionId, self._subscriptionCallbackFunction)


class BackgroundThread(object):
    _thread: threading.Thread  # A thread to run the event loop
    _eventLoop: asyncio.AbstractEventLoop  # Event loop that is running so that client can add coroutine
    _eventLoopReadyEvent: threading.Event  # An event that signals the event loop is ready

    def __init__(self):
        self._eventLoopReadyEvent = threading.Event()
        self._thread = threading.Thread(target=self._RunEventLoop)
        self._thread.start()
        # block and wait for the signal to make sure the event loop is created and set in the _thread
        self._eventLoopReadyEvent.wait()

    def _RunEventLoop(self):
        # create a new event loop in a background thread
        self._eventLoop = asyncio.new_event_loop()
        # set the created loop as the current event loop for this thread
        asyncio.set_event_loop(self._eventLoop)
        # signals that the event loop is now ready
        self._eventLoopReadyEvent.set()
        self._eventLoop.run_forever()

    def RunCoroutine(self, coroutine: Callable):
        """Schedule a coroutine to run on the event loop from another thread"""
        return asyncio.run_coroutine_threadsafe(coroutine, self._eventLoop)

    def __del__(self):
        self.Destroy()

    def Destroy(self):
        if self._eventLoop.is_closed():
            return
        # cancel all tasks in the event loop
        for task in asyncio.all_tasks(loop=self._eventLoop):
            task.cancel()
        # run the loop briefly to let cancellations propagate
        self._eventLoop.call_soon_threadsafe(self._eventLoop.stop)
        self._thread.join()
        self._eventLoop.close()


def _ClearExceptionChainFrames(exception: BaseException) -> None:
    """Clears the local variables of every frame referenced by the tracebacks of an exception and its causes.

    Frames that are still executing cannot be cleared and are skipped by traceback.clear_frames.
    """
    # Track visited exceptions since __cause__ and __context__ can point at the same exception, or loop.
    visitedExceptionIds = set()
    pendingExceptions: List[BaseException] = [exception]
    while pendingExceptions:
        currentException = pendingExceptions.pop()
        if id(currentException) in visitedExceptionIds:
            continue
        visitedExceptionIds.add(id(currentException))
        traceback.clear_frames(currentException.__traceback__)
        for linkedException in (currentException.__cause__, currentException.__context__):
            if linkedException is not None:
                pendingExceptions.append(linkedException)


def _PrepareBodyRewind(data: Any, files: Any) -> Optional[Callable[[], None]]:
    """Records where a request body starts, so that the request can be sent a second time.

    :param data: the data argument of the request
    :param files: the files argument of the request
    :return: a function to call before sending again, or None if the body can only be read once.
    """
    bodies = [data]
    if files is not None:
        if not isinstance(files, (collections.abc.Mapping, list, tuple)):
            return None
        entries = files.items() if isinstance(files, collections.abc.Mapping) else files
        bodies.extend(value[1] if isinstance(value, (list, tuple)) else value for _fieldName, value in entries)

    filePositions: List[Tuple[Any, int]] = []
    for body in bodies:
        if hasattr(body, 'read'):
            try:
                position = body.tell()
                body.seek(position)
            except (AttributeError, OSError):
                return None
            filePositions.append((body, position))
        elif hasattr(body, '__iter__') and not isinstance(body, (str, bytes, bytearray, memoryview, list, tuple, collections.abc.Mapping)):
            return None

    def _RewindBody() -> None:
        for fileObject, position in filePositions:
            fileObject.seek(position)

    return _RewindBody


def _GetSentJSONWebToken(request: requests.PreparedRequest) -> Optional[str]:
    """Returns the JSON web token a sent request carried, or None if it authenticated with basic auth only.

    Ask the request rather than the client, whose cached token other threads may have replaced since.
    """
    authorization = request.headers.get('Authorization', '')
    if authorization.startswith('Bearer '):
        return authorization.removeprefix('Bearer ')
    # webstack reads the jwttoken cookie ahead of basic auth
    for cookie in request.headers.get('Cookie', '').split(';'):
        cookieName, _separator, cookieValue = cookie.strip().partition('=')
        if cookieName == 'jwttoken':
            return cookieValue
    return None


class ControllerWebClientRaw(object):
    _baseurl = None  # Base URL of the controller
    _username = None  # Username to login with
    _password = None  # Password to login with
    _headers = None  # Prepared headers for all requests
    _isok = False  # Flag to stop
    _session = None  # Requests session object
    _webSocket: websockets.asyncio.client.ClientConnection = None  # WebSocket used to connect to WebStack for subscriptions
    _subscriptions: dict[str, Subscription]  # Dictionary that stores the subscriptionId(key) and the corresponding subscription(value)
    _subscriptionLock: threading.Lock  # Lock protecting _webSocket and _subscriptions
    _jsonWebTokenLock: threading.Lock  # Lock held while dropping a rejected JSON web token and its cookie
    _backgroundThread: BackgroundThread = None  # The background thread to handle async operations
    _webSocketJSONWebToken: Optional[str] = None  # The JSON web token the current websocket authenticated with, None if it used basic auth

    _threadName: Optional[str] = None  # The last thread this client was used in if we're warning on calls from different threads.

    # Cached JSON decode/encode contexts
    _jsonEncoder: msgspec.json.Encoder
    _jsonDecoder: msgspec.json.Decoder

    def __init__(
        self,
        baseurl: str,
        username: str,
        password: str,
        locale: Optional[str] = None,
        author: Optional[str] = None,
        userAgent: Optional[str] = None,
        additionalHeaders: Optional[Dict[str, str]] = None,
        unixEndpoint: Optional[str] = None,
        tlsSkipVerify: bool = False,
        warnOnUseFromDifferentThreads: bool = False,
    ) -> None:
        self._baseurl = baseurl
        self._username = username
        self._password = password
        self._headers = {}
        self._isok = True

        self._subscriptions = {}
        self._subscriptionLock = threading.Lock()
        self._jsonWebTokenLock = threading.Lock()

        self._jsonEncoder = msgspec.json.Encoder(enc_hook=self._JSONEncodeHook)
        self._jsonDecoder = msgspec.json.Decoder()

        # Create session
        self._session = requests.Session()
        self._session.verify = not tlsSkipVerify

        # Use basic auth by default, use JWT if available
        self._session.auth = JSONWebTokenAuth(self._username, self._password)

        # Add additional headers
        self._headers.update(additionalHeaders or {})

        # Set referer
        self._headers['Referer'] = baseurl

        # Set csrftoken
        # Any string can be the csrftoken
        self._headers['X-CSRFToken'] = 'csrftoken'
        self._session.cookies.set('csrftoken', self._headers['X-CSRFToken'], path='/')

        if unixEndpoint is None:
            # Add retry to deal with closed keep alive connections
            self._session.mount('https://', requests_adapters.HTTPAdapter(max_retries=3))
            self._session.mount('http://', requests_adapters.HTTPAdapter(max_retries=3))
        else:
            self._session.adapters.pop('https://', None)  # we don't use https with unix sockets
            self._session.mount('http://', UnixSocketAdapter(unixEndpoint, max_retries=3))

        # Set locale headers
        self.SetLocale(locale)

        # Set author header
        self.SetAuthor(author)

        # Set user agent header
        self.SetUserAgent(userAgent)

        if warnOnUseFromDifferentThreads:
            self._threadName = threading.current_thread().name
            log.info('initialized client with warning on calls from different threads enabled and this may degrade performance')
            log.info('set "warnOnUseFromDifferentThreads" to "False" to disable this if performance is poor')

    def __del__(self):
        self.Destroy()

    def Destroy(self):
        self.SetDestroy()
        if self._backgroundThread is not None:
            # make sure to stop subscriptions and close the websocket first
            with self._subscriptionLock:
                self._backgroundThread.RunCoroutine(self._StopAllSubscriptions(ControllerGraphClientException(_('Shutting down')))).result()
            # next destroy the thread
            self._backgroundThread.Destroy()
            self._backgroundThread = None

    def SetDestroy(self):
        self._isok = False

    @staticmethod
    def _EncodeMultipartFormData(files: Any) -> Optional[Tuple[bytes, str]]:
        """Encodes in-memory multipart/form-data fields into a request body in a single allocation.

        The requests library hands multipart fields to urllib3, which appends each part to a BytesIO.
        This reallocates and copies on each resize, and the final getvalue() copies again.
        Joining a list of binary parts instead computes the final size up front, and copies only once.

        This optimization only works for fields that are actually in-memory types.
        Anything with more custom handling inside of requests (file descriptors, etc) needs to fall back.

        :param files: multipart fields as a sequence of (fieldName, (filename, data[, contentType[, headers]])) pairs
        :return: the (body, contentType) pair, or None if the fields are not all in-memory.
        """
        if not files or not isinstance(files, (list, tuple)):
            return None

        fields: List[RequestField] = []
        for entry in files:
            # Only the (fieldName, valueTuple) form is handled.
            # requests applies extra filename guessing to the bare-value form, which would change the body.
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                return None
            fieldName, value = entry
            if not isinstance(value, (list, tuple)) or not 2 <= len(value) <= 4:
                return None
            data = value[1]
            if not isinstance(data, _IN_MEMORY_FIELD_DATA_TYPES):
                return None
            field = RequestField(
                name=fieldName,
                data=data,
                filename=value[0],
                headers=value[3] if len(value) == 4 else None,
            )

            # A two-element value carries no content type, and requests leaves it unset rather than guessing.
            # Replicate this behaviour for consistency.
            field.make_multipart(content_type=value[2] if len(value) >= 3 else None)
            fields.append(field)

        # Accumulate our list of encoded fields
        boundary = choose_boundary()
        parts: List[bytes] = []
        for field in fields:
            parts.append(('--%s\r\n' % boundary).encode('latin-1'))
            parts.append(field.render_headers().encode('utf-8'))
            parts.append(field.data.encode('utf-8') if isinstance(field.data, str) else field.data)
            parts.append(b'\r\n')
        parts.append(('--%s--\r\n' % boundary).encode('latin-1'))

        # A binary join performs a single allocation + copy of all the input data
        return b''.join(parts), 'multipart/form-data; boundary=%s' % boundary

    @staticmethod
    def _JSONEncodeHook(obj: Any) -> Any:
        # Convert numpy values to the native python objects that msgspec then re-encodes directly.
        # ujson only handles the numpy types that subclass a python builtin (float64, str_), and raises
        # OverflowError on the integer, boolean and narrow float types, so they cannot reach the fallback below.
        if numpy is not None:
            if isinstance(obj, numpy.ndarray):
                return obj.tolist()
            if isinstance(obj, numpy.generic):
                return obj.item()

        # For other types, fall back to the ujson behaviour (inferring serialization based on members).
        # Splice the encoded output via msgspec.Raw to avoid reprocessing the serialized result.
        return msgspec.Raw(ujson.dumps(obj).encode('utf-8'))

    def EncodeJSON(self, obj: Any) -> bytes:
        """Encodes an object into a JSON request body, tolerating types msgspec cannot serialize natively."""
        return self._jsonEncoder.encode(obj)

    def DecodeJSON(self, data: Union[str, bytes]) -> Any:
        """Decodes a JSON response body, raising APIServerError rather than leaking msgspec.DecodeError."""
        try:
            return self._jsonDecoder.decode(data)
        except msgspec.DecodeError as error:
            raw = data.decode('utf-8', 'replace') if isinstance(data, bytes) else data
            log.exception('caught exception parsing json response: %s: %s', error, raw)
            raise APIServerError(_('Unable to parse server response: %s') % raw[:1000]) from error

    def SetLocale(self, locale=None):
        locale = locale or os.environ.get('LANG', None)

        # Convert locale to language code for http requests
        # en_US.UTF-8 => en-us
        # en_US => en-us
        # en => en
        language = 'en'  # default to en
        if locale is not None and len(locale) > 0:
            language = locale.split('.', 1)[0].replace('_', '-').lower()
        self._headers['Accept-Language'] = language

    def SetAuthor(self, author=None):
        if author is not None and len(author) > 0:
            self._headers['X-Author'] = author
        else:
            self._headers.pop('X-Author', None)

    def SetUserAgent(self, userAgent=None):
        if userAgent is not None and len(userAgent) > 0:
            self._headers['User-Agent'] = userAgent
        else:
            self._headers.pop('User-Agent', None)

    def Request(
        self,
        method: str,
        path: str,
        timeout: float = 5,
        headers: Optional[Dict[str, str]] = None,
        **kwargs: Any,
    ) -> requests.Response:
        if timeout < 1e-6:
            raise WebstackClientError(_('Timeout value (%s sec) is too small') % timeout)

        url = self._baseurl + path

        # Set all the headers prepared for this client
        headers = dict(headers or {})
        headers.update(self._headers)

        if 'allow_redirects' not in kwargs:
            # by default, disallow redirect since DELETE with redirection is too dangerous
            kwargs['allow_redirects'] = method in ('HEAD', 'GET', 'POST')

        if self._threadName is not None:
            currentName = threading.current_thread().name
            if currentName != self._threadName:
                log.warning('client has been called across multiple threads, was "%s", now "%s"', self._threadName, currentName)
                self._threadName = currentName

        # sending the request reads any file in the body to its end, so record where each one starts
        rewindBody = _PrepareBodyRewind(kwargs.get('data'), kwargs.get('files'))
        response = self._session.request(method=method, url=url, timeout=timeout, headers=headers, **kwargs)

        # if the response is 401 and JSON web token was used, it is possible that the token has expired
        if response.status_code == 401 and isinstance(self._session.auth, JSONWebTokenAuth):
            # another thread may have cleared or renewed the token already, so go by what this request sent
            sentJSONWebToken = _GetSentJSONWebToken(response.request)
            if sentJSONWebToken is not None:
                log.debug('request %s %s received unauthorized error, clearing cached json web token', method, url)
                self._ClearRejectedJSONWebToken(sentJSONWebToken)
                # retry to fetch a new token via basic auth, unless the body is gone
                if rewindBody is not None:
                    rewindBody()
                    response = self._session.request(method=method, url=url, timeout=timeout, headers=headers, **kwargs)

        # in verbose logging, log the caller
        if log.isEnabledFor(5):  # logging.VERBOSE might not be available in the system
            log.verbose('request %s %s response %s took %.03f seconds:\n%s', method, url, response.status_code, response.elapsed.total_seconds(), '\n'.join([line.strip() for line in traceback.format_stack()[:-1]]))
        return response

    # Python port of the javascript API Call function
    def APICall(
        self,
        method: str,
        path: str = '',
        params: Optional[Dict[str, Any]] = None,
        fields: Optional[Union[List[str], Dict[str, Any]]] = None,
        data: Optional[Union[str, Dict[str, Any]]] = None,
        headers: Optional[Dict[str, str]] = None,
        expectedStatusCode: Optional[int] = None,
        files: Optional[Dict[str, Any]] = None,
        timeout: float = 5,
        apiVersion: str = 'v1',
        parseJsonResponse: bool = True,
    ) -> Any:
        path = '/api/%s/%s' % (apiVersion, path.lstrip('/'))
        if apiVersion == 'v1' and not path.endswith('/'):
            path += '/'
        elif apiVersion == 'v2' and path.endswith('/'):
            path = path[:-1]

        if params is None:
            params = {}

        params['format'] = 'json'

        if fields is not None:
            params['fields'] = fields

        # TODO(ziyan): implicit order by pk, is this necessary?
        # if 'order_by' not in params:
        #     params['order_by'] = 'pk'

        method = method.upper()

        if headers is None:
            headers = {}

        # Sanitize header keys as lower case so that further presence checks can use hash lookups
        headers = {key.lower(): value for key, value in headers.items()}

        # If the files consist of only in-memory data, encode the body ourselves.
        # Requests uses BytesIO, which performs unnecessary copies/doubling operations that we can avoid.
        if files is not None and data is None and 'content-type' not in headers:
            encodedMultipart = self._EncodeMultipartFormData(files)
            if encodedMultipart is not None:
                data, headers['content-type'] = encodedMultipart
                files = None

        # GET/HEAD must not carry a request body
        # Some forwarding proxies (e.g. privoxy) hang when a GET arrives with a body,
        # since python sends the body in a separate TCP segment that the proxy does not expect on GET
        if data is None and files is None and method not in ('GET', 'HEAD'):
            data = {}

        # Default to json content type if not using multipart/form-data
        if 'content-type' not in headers and files is None and data is not None:
            headers['content-type'] = 'application/json'
            data = self.EncodeJSON(data)

        if 'accept' not in headers:
            headers['accept'] = 'application/json'

        response = self.Request(method, path, params=params, data=data, files=files, headers=headers, timeout=timeout)

        # Errors always come back as JSON, even from endpoints that serve another content type on
        # success, so decode the body whenever it could be carrying one
        raw = response.content.decode('utf-8', 'replace').strip()
        content: Optional[Dict[str, Any]] = None
        if len(raw) > 0 and (parseJsonResponse or response.status_code >= 400):
            content = self.DecodeJSON(raw)

        # First check error
        if content is not None and 'error_message' in content:
            raise APIServerError(content['error_message'], errorcode=content.get('error_code', None), inputcommand=path, detailInfoType=content.get('detailInfoType', None), detailInfo=content.get('detailInfo', None))

        if content is not None and 'error' in content:
            raise APIServerError(content['error'].get('message', raw), inputcommand=path)

        if response.status_code >= 400:
            raise APIServerError(_('Unexpected server response %d: %s') % (response.status_code, raw))

        # TODO(ziyan): Figure out the expected status code from method
        #              Some APIs were miss-implemented to not return standard status code.
        if not expectedStatusCode:
            expectedStatusCode = {
                'GET': 200,
                'POST': 201,
                'DELETE': 204,
                'PUT': 202,
                'PATCH': 201,
            }.get(method, 200)

        # Check expected status code
        if response.status_code != expectedStatusCode:
            log.error('response status code is %d, expecting %d for %s %s: %s', response.status_code, expectedStatusCode, method, path, raw)
            raise APIServerError(_('Unexpected server response %d: %s') % (response.status_code, raw))

        # Hand back the body untouched for endpoints whose successful response is not JSON
        if not parseJsonResponse:
            return response.content

        return content

    def CallGraphAPI(
        self,
        query: str,
        variables: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 5.0,
    ) -> Dict[str, Any]:
        # prepare the headers
        if headers is None:
            headers = {}
        headers['Content-Type'] = 'application/json'
        headers['Accept'] = 'application/json'

        try:
            return self._CallGraphAPIOnce(query, variables, headers, timeout)
        except ControllerGraphClientException as e:
            # The graph API reports a rejected token as an error in a 200 response rather than as a 401,
            # so Request() cannot renew it. A token is rejected once the controller behind the URL changes,
            # such as when a cluster failover moves the address to another controller.
            # Without renewing it, every later call would fail even though the credentials are still valid.
            if e.errorCode != 'unauthorized' or e.response is None or not isinstance(self._session.auth, JSONWebTokenAuth):
                raise
            sentJSONWebToken = _GetSentJSONWebToken(e.response.request)
            if sentJSONWebToken is None:
                raise
            if self._ClearRejectedJSONWebToken(sentJSONWebToken):
                log.warning('graph query to %s was rejected as unauthorized, cleared cached json web token and retrying with basic auth', self._baseurl)
            # Retry once, with either basic auth or a token a concurrent request renewed in the meantime.
            # The rejected request was never executed, since authorization is checked before any resolver runs.
            return self._CallGraphAPIOnce(query, variables, headers, timeout)

    def _CallGraphAPIOnce(
        self,
        query: str,
        variables: Optional[Dict[str, Any]],
        headers: Dict[str, str],
        timeout: float,
    ) -> Dict[str, Any]:
        # make the request
        response = self.Request(
            'POST',
            '/api/v2/graphql',
            headers=headers,
            data=self.EncodeJSON(
                {
                    'query': query,
                    'variables': variables or {},
                },
            ),
            timeout=timeout,
        )

        # try to parse response
        raw = response.content.decode('utf-8', 'replace').strip()

        # response must be 200 OK
        statusCode = response.status_code
        if statusCode != 200:
            raise ControllerGraphClientException(_('Unexpected server response %d: %s') % (statusCode, raw), statusCode=statusCode, response=response)

        # decode the response content
        content: Optional[Dict[str, Any]] = None
        if len(raw) > 0:
            try:
                content = self.DecodeJSON(raw)
            except APIServerError:
                # DecodeJSON already logged the failure, leave content as None so that the checks
                # below report it as ControllerGraphClientException carrying the status code and response
                pass

        # raise any error returned
        if content is not None and 'errors' in content and len(content['errors']) > 0:
            message: str = content['errors'][0].get('message', raw)
            errorCode: Optional[str] = None
            if 'extensions' in content['errors'][0]:
                errorCode = content['errors'][0]['extensions'].get('errorCode', None)
            raise ControllerGraphClientException(message, statusCode=statusCode, content=content, response=response, errorCode=errorCode)

        if content is None or 'data' not in content:
            raise ControllerGraphClientException(_('Unexpected server response %d: %s') % (statusCode, raw), statusCode=statusCode, response=response)

        return content['data']

    def _EnsureWebSocketConnection(self):
        if self._backgroundThread is None:
            # create the background thread for async operations
            self._backgroundThread = BackgroundThread()
        if self._webSocket is None:
            # wait until the connection is established
            self._backgroundThread.RunCoroutine(self._OpenWebSocketConnection()).result()
            # start listening without blocking
            self._backgroundThread.RunCoroutine(self._ListenToWebSocket())

    def _IsWebSocketConnectionOpen(self):
        return self._webSocket is not None

    async def _CloseWebSocket(self):
        if self._webSocket is not None:
            await self._webSocket.close()
            self._webSocket = None

    def _ClearRejectedJSONWebToken(self, rejectedJSONWebToken: str) -> bool:
        """Drops a token the server rejected, so that the next request authenticates with basic auth.

        Returns:
            True if the cached token was dropped, False if it had already been replaced.
        """
        # one thread at a time, removing a cookie that another thread just removed raises KeyError
        with self._jsonWebTokenLock:
            cleared = self._session.auth.ClearJSONWebToken(rejectedJSONWebToken)
            # The session also keeps the token from the Set-Cookie header, and webstack reads that cookie whenever no bearer token is sent.
            # Webstack rejects a request carrying an invalid token without trying basic auth,
            # so the retry would fail the same way unless the cookie is dropped too.
            rejectedCookies = [cookie for cookie in self._session.cookies if cookie.name == 'jwttoken' and cookie.value == rejectedJSONWebToken]
            for cookie in rejectedCookies:
                self._session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        return cleared

    def _ClearJSONWebTokenIfWebSocketUnauthorized(self, error: Exception) -> None:
        """Drops the cached token if the server closed the websocket because it rejected that token.

        Subscribers resubscribe from their error callback, so this must run before they are notified.
        Otherwise the new websocket would authenticate with the same rejected token.
        """
        if not isinstance(error, websockets.exceptions.ConnectionClosed):
            return
        if error.rcvd is None or error.rcvd.code != _webSocketUnauthorizedCloseCode:
            return
        if self._webSocketJSONWebToken is None or not isinstance(self._session.auth, JSONWebTokenAuth):
            return
        if self._ClearRejectedJSONWebToken(self._webSocketJSONWebToken):
            log.warning('websocket to %s was closed as unauthorized, cleared cached json web token so the next connection uses basic auth', self._baseurl)

    async def _OpenWebSocketConnection(self):
        # URL to http GraphQL endpoint on Mujin controller
        path = '/api/v2/graphql'
        try:
            # make a test call to check for http to https upgrades, if there is any
            response = self.Request('HEAD', path)
            parsedUrl = urlparse(response.url)
        except Exception as e:
            log.exception('failed to query graphql endpoint: %s', e)
            # The tracebacks of the requests/urllib3 exception chain keep their frames alive.
            # These frames pin the session, its adapters and the exceptions themselves, forming reference cycles.
            # Clear the frames now that the failure has been logged so that we don't need cyclic GC enabled.
            _ClearExceptionChainFrames(e)
            # fall back to original URL
            parsedUrl = urlparse(self._baseurl + path)

        # Read the credentials after the probe, which renews the cached token if the server rejects it with a 401.
        authorization = self._session.auth.GetAuthorizationHeader()
        self._webSocketJSONWebToken = None
        if isinstance(self._session.auth, JSONWebTokenAuth):
            self._webSocketJSONWebToken = self._session.auth.GetJSONWebToken()

        # parse url and handle different scheme
        sslContext = None
        webSocketScheme = ''
        if parsedUrl.scheme == 'https':
            webSocketScheme = 'wss'
            # re-use the current requests session settings for validating TLS certificates
            if self._session.verify:
                sslContext = ssl.create_default_context()
            else:
                sslContext = ssl._create_unverified_context()
        elif parsedUrl.scheme == 'http':
            webSocketScheme = 'ws'
        uri = '%s://%s%s' % (webSocketScheme, parsedUrl.netloc, parsedUrl.path)

        # prepare the headers
        headers = copy.deepcopy(self._headers)
        headers['Content-Type'] = 'application/json'
        headers['Accept'] = 'application/json'
        subprotocols = ['graphql-ws']

        # decide on using unix socket or not
        adapter = self._session.adapters.get('http://')
        if isinstance(adapter, UnixSocketAdapter):
            self._webSocket = await websockets.unix_connect(
                path=adapter.get_unix_endpoint(),
                uri=uri,
                subprotocols=subprotocols,
                additional_headers=headers,
                ssl=sslContext,
                # accept all frames sent by the controller
                max_size=None,
            )
        else:
            self._webSocket = await websockets.connect(
                uri=uri,
                subprotocols=subprotocols,
                additional_headers=headers,
                ssl=sslContext,
                # accept all frames sent by the controller
                max_size=None,
            )

        # text=True keeps this a text frame, as required by the graphql-ws subprotocol,
        # since websockets would otherwise send the encoded bytes as a binary frame
        await self._webSocket.send(
            self.EncodeJSON(
                {
                    'type': 'connection_init',
                    'payload': {
                        'Authorization': authorization,
                    },
                },
            ),
            text=True,
        )

    async def _ListenToWebSocket(self):
        try:
            async for response in self._webSocket:
                # stop if stop is requested
                if not self._isok:
                    break

                # parse the result
                content = None
                if len(response) > 0:
                    try:
                        content = self.DecodeJSON(response)
                    except APIServerError:
                        # DecodeJSON already logged the failure, leave content as None so that the sanity
                        # check below raises and the outer handler stops all subscriptions with the error
                        pass

                # sanity checks
                if content is None or 'type' not in content:
                    # raise an error, this should never happen
                    raise ControllerGraphClientException(_('Unexpected server response: %s') % (response))

                # handle control messages
                contentType = content['type']
                if contentType == 'connection_ack':
                    log.debug('received connection_ack')
                    continue
                if contentType == 'ka':
                    # received keep-alive "ka" message
                    continue

                # sanity checks
                if 'id' not in content:
                    # raise an error, this should never happen
                    raise ControllerGraphClientException(_('Unexpected server response, missing id: %s') % (response))

                # reply back to subscribers
                with self._subscriptionLock:
                    # select the right subscription
                    subscriptionId = content['id']
                    subscription = self._subscriptions.get(subscriptionId)
                    if subscription is None:
                        # subscriber is gone
                        continue

                    # return if there is an error
                    if 'payload' in content and 'errors' in content['payload'] and len(content['payload']['errors']) > 0:
                        message = content['payload']['errors'][0].get('message', response)
                        errorCode = None
                        if 'extensions' in content['payload']['errors'][0]:
                            errorCode = content['payload']['errors'][0]['extensions'].get('errorCode', None)
                        subscription.GetSubscriptionCallbackFunction()(error=ControllerGraphClientException(message, content=content, errorCode=errorCode), response=None)
                        continue

                    # return the payload
                    subscription.GetSubscriptionCallbackFunction()(error=None, response=content.get('payload') or {})

        except Exception as e:
            log.exception('caught WebSocket exception: %s', e)
            self._ClearJSONWebTokenIfWebSocketUnauthorized(e)
            with self._subscriptionLock:
                await self._StopAllSubscriptions(ControllerGraphClientException(_('Failed to listen to WebSocket: %s') % (e)))

    async def _StopAllSubscriptions(self, error: Optional[ControllerGraphClientException]):
        """Needs to run under self._subscriptionLock"""
        # close the websocket
        await self._CloseWebSocket()
        # send a message back to the callers using the callback function and drop all subscriptions
        for subscriptionId, subscription in self._subscriptions.items():
            subscription.GetSubscriptionCallbackFunction()(error=error, response=None)
        self._subscriptions.clear()

    def SubscribeGraphAPI(self, query: str, callbackFunction: Callable[[Optional[ControllerGraphClientException], Optional[dict]], None], variables: Optional[dict] = None, timeout: float = 5.0) -> Subscription:
        """Subscribes to changes on Mujin controller.

        Args:
            query (string): a query to subscribe to the service (e.g. "subscription {SubscribeWebStackState(interval:\"5s\"){synchronizer{messages}}}")
            variables (dict): variables that should be passed into the query if necessary
            callbackFunction (func): a callback function to process the response data that is received from the subscription
        """
        # create a new subscription
        subscriptionId = str(uuid.uuid4())
        subscription = Subscription(subscriptionId, callbackFunction)

        async def _Subscribe():
            try:
                # start a new subscription on the WebSocket connection
                message = {
                    'id': subscription.GetSubscriptionID(),
                    'type': 'start',
                    'payload': {'query': query},
                }
                if variables:
                    message['payload']['variables'] = variables
                await self._webSocket.send(self.EncodeJSON(message), text=True)
            except Exception as e:
                log.exception('caught WebSocket exception: %s', e)
                self._ClearJSONWebTokenIfWebSocketUnauthorized(e)
                await self._StopAllSubscriptions(ControllerGraphClientException(_('Failed to subscribe: %s') % (e)))

        with self._subscriptionLock:
            # make sure the websocket connection is running
            self._EnsureWebSocketConnection()

            # wait until the subscription is created
            future = self._backgroundThread.RunCoroutine(_Subscribe())
        try:
            # wait for the subscribe outside _subscriptionLock to avoid deadlocking
            # with websocket callbacks that may acquire the same lock while resolving
            future.result(timeout=timeout)
        except Exception as e:
            raise ControllerGraphClientException(f'Failed to subscribe within timeout: {e}')
        with self._subscriptionLock:
            self._subscriptions[subscriptionId] = subscription
        return subscription

    def UnsubscribeGraphAPI(self, subscription: Subscription, timeout: float = 5.0):
        """Unsubscribes to Mujin controller.

        Args:
            subscription (Subscription): the subscription that the user wants to unsubscribe
        """
        subscriptionId = subscription.GetSubscriptionID()

        async def _Unsubscribe():
            try:
                await self._webSocket.send(
                    self.EncodeJSON(
                        {
                            'id': subscriptionId,
                            'type': 'stop',
                        },
                    ),
                    text=True,
                )
            except Exception as e:
                log.exception('caught WebSocket exception: %s', e)
                self._ClearJSONWebTokenIfWebSocketUnauthorized(e)
                await self._StopAllSubscriptions(ControllerGraphClientException(_('Failed to unsubscribe: %s') % (e)))

        with self._subscriptionLock:
            # nothing to do if websocket is not established
            if not self._IsWebSocketConnectionOpen():
                return
            # check if self._subscriptionIds has subscriptionId
            if subscriptionId not in self._subscriptions:
                return
            # request unsubscribe under lock
            future = self._backgroundThread.RunCoroutine(_Unsubscribe())
        try:
            # wait for the async result outside the lock
            future.result(timeout=timeout)
        except Exception as e:
            log.exception('timeout or error while unsubscribing: %s', e)

        # re-acquire lock to safely modify the dictionary and check for shutdown
        with self._subscriptionLock:
            self._subscriptions.pop(subscriptionId, None)

            # close the websocket connection if no more subscribers are left
            if len(self._subscriptions) == 0 and self._IsWebSocketConnectionOpen():
                self._backgroundThread.RunCoroutine(self._CloseWebSocket())
