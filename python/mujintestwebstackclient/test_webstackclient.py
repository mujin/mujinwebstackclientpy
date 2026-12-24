# -*- coding: utf-8 -*-

import io
import msgspec
import pytest
import requests_mock
import random
import requests.models
import sys
import copy
import graphql
import urllib3.filepost

from unittest import mock

from mujinwebstackclient import controllerwebclientraw
from mujinwebstackclient.webstackclient import WebstackClient
from mujinwebstackclient.webstackclientutils import QueryIterator, GetMaximumQueryLimit
from mujinwebstackclient.webstackgraphclientutils import GraphQueryIterator, LazyGraphQuery


def _RegisterMockGetScenesAPI(mocker, totalCount):
    """Dynamically mocks the webstack GetScenes API

    mocker (requests_mock.Mocker): Mocker object
    totalCount (int): The total number of scenes to be supported
    """

    def _GetResponse(request, context):
        offset = int(request.qs['offset'][0])
        limit = int(request.qs['limit'][0])

        # validate the limit
        if limit > GetMaximumQueryLimit(0):
            context.status_code = 400
            return

        context.status_code = 200
        return {
            'objects': [{'id': str(index)} for index in range(offset, min(offset + limit, totalCount))],
            'meta': {
                'total_count': totalCount,
                'limit': limit,
                'offset': offset,
            },
        }

    mocker.register_uri('GET', requests_mock.ANY, additional_matcher=lambda request: request.url.startswith('http://controller/api/v1/scene/'), json=_GetResponse)


def _RegisterMockListEnvironmentsAPI(mocker, totalCount):
    """Dynamically mocks the webstack ListEnvironments GraphQL API

    mocker (requests_mock.Mocker): Mocker object
    totalCount (int): The total number of environments to be supported
    """

    def _GetResponse(request, context):
        jsonRequest = request.json()
        rawQuery = jsonRequest.get('query')
        variables = jsonRequest.get('variables')

        # parse the query
        query = graphql.parse(rawQuery).definitions[0]

        # handle different versions of the library
        if sys.version_info.major > 2:
            assert query.operation.value == 'query'
        else:
            assert query.operation == 'query'

        listEnvironmentsSelection = query.selection_set.selections[0]
        assert listEnvironmentsSelection.name.value == 'ListEnvironments'

        # loop over the selected options arguments
        offset, first = None, None
        for argument in listEnvironmentsSelection.arguments:
            if argument.name.value != 'options':
                continue

            # handle different versions of the library
            variableNodeType = None
            if sys.version_info.major > 2:
                variableNodeType = graphql.VariableNode
            else:
                variableNodeType = graphql.language.ast.Variable

            # handle variables
            if isinstance(argument.value, variableNodeType):
                variableName = argument.value.name.value
                assert variableName in variables, 'missing variable %s in query' % variableName
                options = variables.get(variableName)
                for name in options:
                    if name == 'first':
                        first = options[name]
                    if name == 'offset':
                        offset = options[name]
            # handle directly embedded values
            else:
                for field in argument.value.fields:
                    if field.name.value == 'first':
                        first = int(field.value.value)
                    if field.name.value == 'offset':
                        offset = int(field.value.value)

        # validate the limit
        if first > GetMaximumQueryLimit(0):
            context.status_code = 400
            return

        # construct the return value
        result = {}
        for selection in listEnvironmentsSelection.selection_set.selections:
            if selection.name.value == 'environments':
                result.setdefault('data', {})
                result['data'].setdefault('ListEnvironments', {})
                result['data']['ListEnvironments']['environments'] = []
                # populate the environments
                for index in range(offset, min(offset + first, totalCount)):
                    environment = {}
                    for subSelection in selection.selection_set.selections:
                        if subSelection.name.value == '__typename':
                            environment['__typename'] = 'Environment'
                        if subSelection.name.value == 'id':
                            environment['id'] = str(index)
                    result['data']['ListEnvironments']['environments'].append(environment)
                continue
            if selection.name.value == 'meta':
                result.setdefault('data', {})
                result['data'].setdefault('ListEnvironments', {})
                result['data']['ListEnvironments']['meta'] = {'totalCount': totalCount}
                continue
            if selection.name.value == '__typename':
                result.setdefault('data', {})
                result['data'].setdefault('ListEnvironments', {})
                result['data']['ListEnvironments']['__typename'] = 'ListEnvironmentsReturnValue'

        context.status_code = 200
        return result

    mocker.register_uri('POST', requests_mock.ANY, additional_matcher=lambda request: request.url.startswith('http://controller/api/v2/graphql'), json=_GetResponse)


@pytest.mark.parametrize(
    'url, username, password',
    [
        ('http://controller', 'mujin', 'mujin'),
        ('http://controller:8080', 'mujin', 'mujin'),
        ('http://127.0.0.1', 'testuser', 'pass'),
        ('http://127.0.0.1:8080', 'testuser', 'pass'),
    ],
)
def test_PingAndLogin(url, username, password):
    with requests_mock.Mocker() as mock:
        mock.head('%s/u/%s/' % (url, username))
        webclient = WebstackClient(url, username, password)
        webclient.Ping()
        webclient.Login()
        assert webclient.IsLoggedIn()


def test_RestartController():
    with requests_mock.Mocker() as mock:
        mock.post('http://controller/restartserver/')
        WebstackClient('http://controller', 'mujin', 'mujin').RestartController()


def test_GetScenes():
    with requests_mock.Mocker() as mock:
        _RegisterMockGetScenesAPI(mock, 101)
        scenes = WebstackClient('http://controller', 'mujin', 'mujin').GetScenes(limit=100)
        assert len(scenes) == 100
        assert scenes.offset == 0
        assert scenes.limit == 100
        assert scenes.totalCount == 101


def test_QueryIteratorAndLazyQuery():
    totalCount = 1000
    webstackclient = WebstackClient('http://controller', 'mujin', 'mujin')

    # iterate through all scenes
    with requests_mock.Mocker() as mock:
        _RegisterMockGetScenesAPI(mock, totalCount)

        # test iterator
        count = 0
        for index, scene in enumerate(QueryIterator(webstackclient.GetScenes)):
            count += 1
            assert scene['id'] == str(index)
        assert count == totalCount

        # test lazy query
        scenes = webstackclient.GetScenes()
        assert len(scenes) == totalCount
        for index in range(totalCount):
            assert scenes[index]['id'] == str(index)

    # iterate through all scenes with offset and limit
    with requests_mock.Mocker() as mock:
        _RegisterMockGetScenesAPI(mock, totalCount)

        initialOffset = 5
        initialLimit = 555

        # test iterator
        count = 0
        for index, scene in enumerate(QueryIterator(webstackclient.GetScenes, offset=initialOffset, limit=initialLimit)):
            count += 1
            assert scene['id'] == str(index + initialOffset)
        assert count == initialLimit

        # test lazy query
        scenes = webstackclient.GetScenes(offset=initialOffset, limit=initialLimit)
        assert len(scenes) == initialLimit
        for index in range(initialLimit):
            assert scenes[index]['id'] == str(index + initialOffset)


def test_GraphQueryIteratorAndLazyGraphQuery():
    totalCount = 1000
    webstackclient = WebstackClient('http://controller', 'mujin', 'mujin')

    # iterate through all environments
    with requests_mock.Mocker() as mock:
        _RegisterMockListEnvironmentsAPI(mock, totalCount)

        # test iterator
        count = 0
        for index, environment in enumerate(GraphQueryIterator(webstackclient.graphApi.ListEnvironments, fields={'environments': {'id': None}})):
            count += 1
            assert environment['id'] == str(index)
        assert count == totalCount

        # test iterator without field selection
        assert len(list(GraphQueryIterator(webstackclient.graphApi.ListEnvironments, fields={}))) == 0
        assert len(list(GraphQueryIterator(webstackclient.graphApi.ListEnvironments, fields=None))) == 0

        # test lazy query
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None}})
        assert 'meta' not in queryResult
        assert '__typename' not in queryResult
        assert 'environments' in queryResult
        environments = queryResult['environments']
        assert len(environments) == totalCount
        for index in range(totalCount):
            assert environments[index]['id'] == str(index)

    # iterate through all environments with offset and limit
    with requests_mock.Mocker() as mock:
        _RegisterMockListEnvironmentsAPI(mock, totalCount)

        initialOffset = 5
        initialLimit = 555

        # test iterator
        count = 0
        for index, environment in enumerate(GraphQueryIterator(webstackclient.graphApi.ListEnvironments, fields={'environments': {'id': None}}, options={'offset': initialOffset, 'first': initialLimit})):
            count += 1
            assert environment['id'] == str(index + initialOffset)
        assert count == initialLimit

        # test iterator without field selection
        assert len(list(GraphQueryIterator(webstackclient.graphApi.ListEnvironments, fields={}, options={'offset': initialOffset, 'first': initialLimit}))) == 0
        assert len(list(GraphQueryIterator(webstackclient.graphApi.ListEnvironments, fields=None, options={'offset': initialOffset, 'first': initialLimit}))) == 0

        # test lazy query
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None}}, options={'offset': initialOffset, 'first': initialLimit})
        assert 'meta' not in queryResult
        assert '__typename' not in queryResult
        assert 'environments' in queryResult
        environments = queryResult['environments']
        assert len(environments) == initialLimit
        for index in range(initialLimit):
            assert environments[index]['id'] == str(index + initialOffset)

    with requests_mock.Mocker() as mock:
        _RegisterMockListEnvironmentsAPI(mock, totalCount)

        # query with no fields
        queryResult = webstackclient.graphApi.ListEnvironments()
        assert queryResult == {
            '__typename': 'ListEnvironmentsReturnValue',
        }

        # query with empty fields
        queryResult = webstackclient.graphApi.ListEnvironments(fields={})
        assert queryResult == {
            '__typename': 'ListEnvironmentsReturnValue',
        }

        # query __typename
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'__typename': None})
        assert queryResult == {
            '__typename': 'ListEnvironmentsReturnValue',
        }

        # query __typename in subselection
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'__typename': None}}, options={'first': 1})
        assert queryResult == {
            'environments': [
                {'__typename': 'Environment'},
            ],
        }
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'__typename': None}}, options={'first': 2})
        assert queryResult == {
            'environments': [
                {'__typename': 'Environment'},
                {'__typename': 'Environment'},
            ],
        }

        # with offset
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None, '__typename': None}}, options={'first': 1, 'offset': totalCount * 2})
        assert queryResult == {
            'environments': [],
        }
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None, '__typename': None}}, options={'first': 2, 'offset': 2})
        assert queryResult == {
            'environments': [
                {'id': '2', '__typename': 'Environment'},
                {'id': '3', '__typename': 'Environment'},
            ],
        }

        # without __typename
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None}}, options={'first': 1, 'offset': 0})
        assert queryResult == {
            'environments': [
                {'id': '0'},
            ],
        }
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None}}, options={'first': 2, 'offset': 2})
        assert queryResult == {
            'environments': [
                {'id': '2'},
                {'id': '3'},
            ],
        }

        # query meta
        queryResult = webstackclient.graphApi.ListEnvironments(fields={'meta': {'totalCount': None}})
        assert queryResult == {
            'meta': {
                'totalCount': totalCount,
            },
        }


def _CountTotalCountQueries(mocker):
    """number of requests in the history that asked webstack for the total count"""
    return sum('totalCount' in request.json()['query'] for request in mocker.request_history)


def test_LazyGraphQueryOnlyRequestsTotalCountWhenSelected():
    """the total count is a scan of the whole matching set on the server, so it is asked for only
    when the caller selected meta or when something genuinely needs a length
    """
    totalCount = 2500  # more than one page, so paging would show up in the request count
    webstackclient = WebstackClient('http://controller', 'mujin', 'mujin')

    # a limit that fits one page is complete after the first call, so it needs no count
    with requests_mock.Mocker() as mock:
        _RegisterMockListEnvironmentsAPI(mock, totalCount)

        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None}}, options={'first': 1})
        environments = queryResult['environments']
        assert [environment['id'] for environment in environments] == ['0']
        assert 'meta' not in queryResult
        assert len(mock.request_history) == 1
        assert _CountTotalCountQueries(mock) == 0
        # the payload keeps the list-like helpers
        assert isinstance(environments, LazyGraphQuery)
        assert len(environments) == 1
        environments.FetchAll()
        assert _CountTotalCountQueries(mock) == 0

    # selecting meta on that same query still returns the count
    with requests_mock.Mocker() as mock:
        _RegisterMockListEnvironmentsAPI(mock, totalCount)

        queryResult = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None}, 'meta': {'totalCount': None}}, options={'first': 1})
        assert queryResult['meta'] == {'totalCount': totalCount}
        assert _CountTotalCountQueries(mock) == 1

    # a query that has to page costs no count until something needs a length
    with requests_mock.Mocker() as mock:
        _RegisterMockListEnvironmentsAPI(mock, totalCount)

        environments = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None}})['environments']
        assert _CountTotalCountQueries(mock) == 0

        # truthiness is answered by the page already fetched, this is the "result or []" shape
        assert bool(environments) is True
        assert _CountTotalCountQueries(mock) == 0

        # an index inside that page is answered from it too
        assert environments[0]['id'] == '0'
        assert _CountTotalCountQueries(mock) == 0

        # iterating stops on a short page and never needs a total
        assert [environment['id'] for environment in environments] == [str(index) for index in range(totalCount)]
        assert _CountTotalCountQueries(mock) == 0

        # only a real length asks for one
        assert len(environments) == totalCount
        assert _CountTotalCountQueries(mock) == 1

    # the count query must keep the caller's field selection. a resolver such as ListBodies only
    # loads, and so only counts, the rows when the data field is selected, and a meta-only query
    # would report zero and make the result look empty
    with requests_mock.Mocker() as mock:
        _RegisterMockListEnvironmentsAPI(mock, totalCount)

        environments = webstackclient.graphApi.ListEnvironments(fields={'environments': {'id': None}})['environments']
        assert len(environments) == totalCount
        countingRequests = [request for request in mock.request_history if 'totalCount' in request.json()['query']]
        assert countingRequests, 'expected a request to fetch the count'
        for request in countingRequests:
            assert 'environments' in request.json()['query'], 'the count was requested without the data selection'


def test_LazyQueryStandardListOperations():
    """test standard list operations"""
    totalCount = 1000
    webstackclient = WebstackClient('http://controller', 'mujin', 'mujin')

    # iterate through all scenes
    with requests_mock.Mocker() as mock:
        _RegisterMockGetScenesAPI(mock, totalCount)

        testItem = {'id': 'testItem'}
        index = random.randint(0, totalCount - 1)
        allScenes = [{'id': str(item)} for item in range(0, totalCount)]

        # test negative index
        scenes = webstackclient.GetScenes()
        assert scenes[-100] == allScenes[-100]
        hasIndexError = False
        try:
            scenes[-totalCount - 1]
        except IndexError:
            hasIndexError = True
        assert hasIndexError

        # test setter
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes[index] = testItem
        expectedScenes[index] = testItem
        assert scenes == expectedScenes

        # test deletion
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        del scenes[index]
        del expectedScenes[index]
        assert scenes == expectedScenes

        # test append
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes.append(testItem)
        expectedScenes.append(testItem)
        assert scenes == expectedScenes

        # test extend
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes.extend([testItem])
        expectedScenes.extend([testItem])
        assert scenes == expectedScenes

        # test insert
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes.insert(index, testItem)
        expectedScenes.insert(index, testItem)
        assert scenes == expectedScenes

        # test index
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        assert scenes.index(expectedScenes[index]) == expectedScenes.index(expectedScenes[index])

        # test pop
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes.pop()
        expectedScenes.pop()
        assert scenes == expectedScenes

        # test count
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        assert scenes.count(expectedScenes[index]) == expectedScenes.count(expectedScenes[index])

        # test contain
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        assert (expectedScenes[index] in scenes) == (expectedScenes[index] in expectedScenes)

        # test remove
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes.remove(expectedScenes[index])
        expectedScenes.remove(expectedScenes[index])
        assert scenes == expectedScenes

        # test reverse
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes.reverse()
        expectedScenes.reverse()
        assert scenes == expectedScenes
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        for scene, expectedScene in zip(reversed(scenes), reversed(expectedScenes)):
            assert scene == expectedScene

        # test sort
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        if sys.version_info.major == 2:  # python 2
            scenes.sort(reverse=True)
            expectedScenes.sort(reverse=True)
            assert scenes == expectedScenes

        # test addition
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        assert scenes + [testItem] == expectedScenes + [testItem]
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes += [testItem]
        expectedScenes += [testItem]
        assert scenes == expectedScenes

        # test multiplication
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        assert scenes * 2 == expectedScenes * 2
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        assert 2 * scenes == 2 * expectedScenes
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes *= 2
        expectedScenes *= 2
        assert scenes == expectedScenes

        # test slice getter
        start = 100
        end = 105
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        assert scenes[start:end] == expectedScenes[start:end]

        # test slice setter
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        scenes[start:end] = [testItem]
        expectedScenes[start:end] = [testItem]
        assert scenes == expectedScenes

        # test slice deletion
        scenes = webstackclient.GetScenes()
        expectedScenes = copy.copy(allScenes)
        del scenes[start:end]
        del expectedScenes[start:end]
        assert scenes == expectedScenes


def test_CreateLogEntriesAcceptsPreEncodedPayloads():
    """A payload handed over as JSON bytes must reach the request body unchanged.

    Callers that already serialized an entry, such as to validate it before uploading, rely on this to avoid
    encoding a second copy of every payload they send.
    """
    webstackclient = WebstackClient.__new__(WebstackClient)
    webstackclient._webclient = mock.Mock()
    webstackclient._webclient.EncodeJSON.side_effect = msgspec.json.Encoder().encode

    logEntry = {
        'occurredAt': '2026-08-12T00:00:00Z',
        'version': 1,
        'soukoExecutionTask': {'taskId': 'cycleCount:C6E3KZP5K1LQMQL5', 'taskType': 'cycleCount'},
    }

    webstackclient.CreateLogEntries(logEntries=[('SoukoExecutionTask', logEntry, {})])
    filesFromDict = webstackclient._webclient.APICall.call_args.kwargs['files']

    webstackclient._webclient.reset_mock()
    webstackclient.CreateLogEntries(logEntries=[('SoukoExecutionTask', msgspec.json.encode(logEntry), {})])
    filesFromBytes = webstackclient._webclient.APICall.call_args.kwargs['files']

    # Both forms put the same bytes on the wire, so a caller can switch to the encoded form freely.
    assert filesFromBytes == filesFromDict
    # The encoded payload went out as given rather than being run through the encoder again.
    webstackclient._webclient.EncodeJSON.assert_not_called()


def test_MultipartBodyMatchesTheEncodingRequestsWouldHaveProduced(monkeypatch):
    """The multipart body is built directly rather than through requests, so it must be byte-identical.

    requests appends every part to a growing BytesIO and copies the result again, which for a batch of
    already-encoded log entries costs several times the size of the body. Sidestepping that is only safe
    if what reaches the server is unchanged, so compare against requests' own encoder part for part.
    """
    # Both encoders pick a random boundary, so pin it to compare the rest of the body
    fixedBoundary = 'ff00ff00ff00ff00ff00ff00ff00ff00'
    monkeypatch.setattr(controllerwebclientraw, 'choose_boundary', lambda: fixedBoundary)
    monkeypatch.setattr(urllib3.filepost, 'choose_boundary', lambda: fixedBoundary)

    files = [
        ('logEntry/soukoExecutionTask', ('', b'{"taskId":"cycleCount:C6E3KZP5K1LQMQL5"}', 'application/json')),
        ('logEntry/soukoExecutionTaskStateUpdate', ('', b'{"version":2}', 'application/json')),
        ('logEntry/unicodePayload', ('', '{"note":"\u65e5\u672c\u8a9e"}', 'application/json')),
        ('attachment', ('response.json', b'{"ok":true}')),
        ('attachment', ('empty.json', b'')),
    ]
    expectedBody, expectedContentType = requests.models.RequestEncodingMixin._encode_files(files, None)

    body, contentType = controllerwebclientraw.ControllerWebClientRaw._EncodeMultipartFormData(files)
    assert body == expectedBody
    assert contentType == expectedContentType


@pytest.mark.parametrize(
    'files',
    [
        [('files', ('a.txt', io.BytesIO(b'contents')))],  # a real file object has to be read by requests
        {'file': b'contents'},  # requests guesses a filename for the mapping form
        [('field', b'contents')],  # and for a bare value, which would change the body
        [('attachment', ('a.json', None))],  # a None payload is dropped by requests, not encoded
        [],  # requests raises its own error for no fields
    ],
)
def test_MultipartEncodingDeclinesFieldsItCannotEncodeItself(files):
    """Anything requests would treat differently must fall back to requests instead of being guessed at."""
    assert controllerwebclientraw.ControllerWebClientRaw._EncodeMultipartFormData(files) is None


def _RegisterMockGraphAPIRejectingJSONWebToken(mocker, rejectedJSONWebToken, renewedJSONWebToken):
    """Mocks a graph API that rejects one token the way webstack does, with an error in a 200 response."""
    authorizationHeaders = []

    def _GetResponse(request, context):
        authorization = request.headers.get('Authorization', '')
        authorizationHeaders.append(authorization)
        context.status_code = 200
        # webstack rejects an invalid token from either the bearer header or the cookie without trying basic auth
        if authorization == 'Bearer %s' % rejectedJSONWebToken or 'jwttoken=%s' % rejectedJSONWebToken in request.headers.get('Cookie', ''):
            return {'errors': [{'message': 'graphcommon: unauthorized', 'extensions': {'errorCode': 'unauthorized'}}], 'data': None}
        if authorization.startswith('Basic '):
            context.headers['Set-Cookie'] = 'jwttoken=%s; Path=/' % renewedJSONWebToken
        return {'data': {'GetEnvironment': {'id': 'environment'}}}

    mocker.post('http://controller/api/v2/graphql', json=_GetResponse)
    return authorizationHeaders


def test_CallGraphAPIRenewsRejectedJSONWebToken():
    webclient = controllerwebclientraw.ControllerWebClientRaw('http://controller', 'mujin', 'mujin')
    # the token is cached both by the auth and by the session cookie jar, as after a real basic auth response
    webclient._session.auth._jsonWebToken = 'rejected'
    webclient._session.cookies.set('jwttoken', 'rejected', domain='controller.local', path='/')
    with requests_mock.Mocker() as mock:
        authorizationHeaders = _RegisterMockGraphAPIRejectingJSONWebToken(mock, 'rejected', 'renewed')
        assert webclient.CallGraphAPI('query { GetEnvironment { id } }') == {'GetEnvironment': {'id': 'environment'}}
        assert authorizationHeaders[0] == 'Bearer rejected'
        assert authorizationHeaders[1].startswith('Basic ')
        assert webclient._session.auth.GetJSONWebToken() == 'renewed'
        assert 'rejected' not in [cookie.value for cookie in webclient._session.cookies if cookie.name == 'jwttoken']

        # later calls go back to using the renewed token
        webclient.CallGraphAPI('query { GetEnvironment { id } }')
        assert authorizationHeaders[2] == 'Bearer renewed'
        assert len(authorizationHeaders) == 3


def test_CallGraphAPIDoesNotRetryUnauthorizedBasicAuth():
    webclient = controllerwebclientraw.ControllerWebClientRaw('http://controller', 'mujin', 'wrong')
    with requests_mock.Mocker() as mock:
        mock.post('http://controller/api/v2/graphql', json={'errors': [{'message': 'graphcommon: unauthorized', 'extensions': {'errorCode': 'unauthorized'}}], 'data': None})
        with pytest.raises(controllerwebclientraw.ControllerGraphClientException) as excinfo:
            webclient.CallGraphAPI('query { GetEnvironment { id } }')
        assert excinfo.value.errorCode == 'unauthorized'
        assert mock.call_count == 1


def test_ClearJSONWebTokenKeepsConcurrentlyRenewedToken():
    auth = controllerwebclientraw.JSONWebTokenAuth('mujin', 'mujin')
    auth._jsonWebToken = 'renewed'
    assert not auth.ClearJSONWebToken('rejected')
    assert auth.GetJSONWebToken() == 'renewed'
    assert auth.ClearJSONWebToken('renewed')
    assert auth.GetJSONWebToken() is None


@pytest.mark.parametrize(
    'closeCode, webSocketJSONWebToken, expectedJSONWebToken',
    [
        # the websocket authenticated with the token the server rejected
        (4401, 'rejected', None),
        # the token was renewed after the websocket opened, so the rejection does not apply to it
        (4401, 'stale', 'rejected'),
        # the websocket used basic auth, so there is no token to blame
        (4401, None, 'rejected'),
        # the websocket closed for a reason unrelated to authorization
        (1011, 'rejected', 'rejected'),
    ],
)
def test_WebSocketUnauthorizedCloseClearsJSONWebToken(closeCode, webSocketJSONWebToken, expectedJSONWebToken):
    import websockets.exceptions
    import websockets.frames

    webclient = controllerwebclientraw.ControllerWebClientRaw('http://controller', 'mujin', 'mujin')
    webclient._session.auth._jsonWebToken = 'rejected'
    webclient._webSocketJSONWebToken = webSocketJSONWebToken
    close = websockets.frames.Close(closeCode, 'unauthorized')
    webclient._ClearJSONWebTokenIfWebSocketUnauthorized(websockets.exceptions.ConnectionClosedError(close, close, True))
    assert webclient._session.auth.GetJSONWebToken() == expectedJSONWebToken


def _RegisterMockUploadAPIRejectingJSONWebToken(mocker):
    sentBodies = []

    def _GetResponse(request, context):
        body = request.body
        sentBodies.append(body if isinstance(body, bytes) else b''.join(body))
        context.status_code = 401 if request.headers['Authorization'] == 'Bearer rejected' else 200
        return {}

    mocker.post('http://controller/fileupload', json=_GetResponse)
    return sentBodies


@pytest.mark.parametrize(
    'uploadFile',
    [
        lambda webclient, fileObject: webclient.Request('POST', '/fileupload', files={'file': fileObject}),
        lambda webclient, fileObject: webclient.Request('POST', '/fileupload', files=[('files', ('name', fileObject))]),
        lambda webclient, fileObject: webclient.Request('POST', '/fileupload', data=fileObject),
    ],
)
def test_RequestResendsWholeFileAfterRenewingJSONWebToken(uploadFile):
    webclient = controllerwebclientraw.ControllerWebClientRaw('http://controller', 'mujin', 'mujin')
    webclient._session.auth._jsonWebToken = 'rejected'
    fileObject = io.BytesIO(b'header:file content')
    fileObject.seek(len(b'header:'))
    with requests_mock.Mocker() as mocker:
        sentBodies = _RegisterMockUploadAPIRejectingJSONWebToken(mocker)
        assert uploadFile(webclient, fileObject).status_code == 200
    assert len(sentBodies) == 2
    for body in sentBodies:
        assert b'file content' in body
        assert b'header:' not in body


def test_RequestDoesNotResendBodyThatCanOnlyBeReadOnce():
    webclient = controllerwebclientraw.ControllerWebClientRaw('http://controller', 'mujin', 'mujin')
    webclient._session.auth._jsonWebToken = 'rejected'
    with requests_mock.Mocker() as mocker:
        sentBodies = _RegisterMockUploadAPIRejectingJSONWebToken(mocker)
        assert webclient.Request('POST', '/fileupload', data=iter([b'file content'])).status_code == 401
        assert sentBodies == [b'file content']
    # the rejected token is still dropped, so that the next request succeeds
    assert webclient._session.auth.GetJSONWebToken() is None
