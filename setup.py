# -*- coding: utf-8 -*-
# Copyright (C) 2012-2014 MUJIN Inc
import os

from setuptools import setup

try:
    from mujinbuildcommon.distributions import Distribution
except ImportError:
    # plain setuptools builds no translations, so a jhbuild build must not fall back to it
    if os.getenv('UNDER_JHBUILD') == 'true':
        raise
    from setuptools.dist import Distribution

setup(
    distclass=Distribution,
    locale_dir='locale',
    # flake8 compliance configuration
    enable_flake8=True,  # Enable checks
    fail_on_flake=True,  # Fail builds when checks fail
)
