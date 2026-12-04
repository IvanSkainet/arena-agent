"""unified_bridge import surface: stdlib imports."""
from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import concurrent.futures
import hashlib
import hmac
import json
import logging
import logging.handlers
import multiprocessing
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import traceback as _traceback
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

import aiohttp
from aiohttp import web

__all__ = [
    "Any", "Dict", "Optional", "Path", "_traceback", "aiohttp", "annotations", "argparse", "asyncio", "base64",
    "collections", "concurrent", "datetime", "hashlib", "hmac", "json", "logging", "multiprocessing", "parse_qs",
    "platform", "re", "secrets", "shlex", "shutil", "signal", "socket", "subprocess", "tempfile", "threading",
    "time", "timezone", "urllib", "urlparse", "uuid", "web", "zipfile",
]
