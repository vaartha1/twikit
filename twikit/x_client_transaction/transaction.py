import asyncio
import re
import bs4
import math
import time
import random
import base64
import hashlib
from typing import Union, List
from functools import reduce
from urllib.parse import urljoin

from curl_cffi import CurlError
from .cubic_curve import Cubic
from .interpolate import interpolate
from .rotation import convert_rotation_to_matrix
from .utils import float_to_hex, is_odd, base64_encode, handle_x_migration

ON_DEMAND_FILE_REGEX = re.compile(
    r"""['|\"]{1}ondemand\.s['|\"]{1}:\s*['|\"]{1}([\w]*)['|\"]{1}""", flags=(re.VERBOSE | re.MULTILINE))
# Fallback: Twitter now uses a two-step chunk mapping where a numeric
# chunk ID maps to 'ondemand.s' and a separate object maps chunk IDs to
# file hashes.  These regexes extract the chunk ID and then resolve it
# to the corresponding hash.
ON_DEMAND_CHUNK_ID_REGEX = re.compile(
    r"""(\d+):\s*['|\"]{1}ondemand\.s['|\"]{1}""", flags=(re.VERBOSE | re.MULTILINE))
INDICES_REGEX = re.compile(
    r"""(\(\w{1}\[(\d{1,2})\],\s*16\))+""", flags=(re.VERBOSE | re.MULTILINE))


# X's newer frontend discovers the signing module through hashed imports.
# The import traversal follows the approach in vladkens/twscrape#380.
X_WEB_ASSET_REGEX = re.compile(r"https://abs\.twimg\.com/x-web/[\w./-]+\.js")
STATIC_IMPORT_REGEX = re.compile(r"""\b(?:from|import)\s*(["'`])([\w./-]+\.js)\1""")
SIGNING_IMPORT_REGEX = re.compile(
    r"""\bimport\(\s*(["'`])([\w./-]+\.js)\1\s*\)\.then\(\s*\(?(\w+)\)?\s*=>\s*\3\.default\(\)"""
)
MAX_STATIC_IMPORTS = 32
MAX_SIGNING_IMPORTS = 32
MAX_IMPORT_DEPTH = 2


async def _get_x_web_indices(html, session, headers):
    entry_assets = list(dict.fromkeys(X_WEB_ASSET_REGEX.findall(html)))
    if any('/entry-client-logged-out' in url for url in entry_assets):
        raise ValueError('X served a logged-out web app during transaction initialization')

    async def fetch(url):
        try:
            response = await session.request(
                method='GET', url=url, headers=headers, allow_redirects=False, timeout=10
            )
            if response.status_code == 200:
                return url, response.text
        except CurlError:
            pass
        return url, ''

    def resolve_imports(assets, pattern):
        urls = (
            urljoin(url, match.group(2))
            for url, body in assets
            for match in pattern.finditer(body)
        )
        return list(dict.fromkeys(url for url in urls if X_WEB_ASSET_REGEX.fullmatch(url)))

    fetched = {}
    level = entry_assets[:MAX_STATIC_IMPORTS]
    static_remaining = MAX_STATIC_IMPORTS
    signing_remaining = MAX_SIGNING_IMPORTS
    for _ in range(MAX_IMPORT_DEPTH + 1):
        if not level:
            break
        assets = await asyncio.gather(*(fetch(url) for url in level))
        fetched.update(assets)
        candidates = resolve_imports(assets, SIGNING_IMPORT_REGEX)
        missing = [url for url in candidates if url not in fetched][:signing_remaining]
        signing_remaining -= len(missing)
        fetched.update(await asyncio.gather(*(fetch(url) for url in missing)))
        for url in candidates:
            indices = [int(match.group(2)) for match in INDICES_REGEX.finditer(fetched.get(url, ''))]
            if len(indices) >= 2:
                return indices

        imports = resolve_imports(assets, STATIC_IMPORT_REGEX)
        level = [url for url in imports if url not in fetched][:static_remaining]
        static_remaining -= len(level)

    return []


class ClientTransaction:
    ADDITIONAL_RANDOM_NUMBER = 3
    DEFAULT_KEYWORD = "obfiowerehiring"
    DEFAULT_ROW_INDEX = None
    DEFAULT_KEY_BYTES_INDICES = None

    def __init__(self):
        self.home_page_response = None

    async def init(self, session, headers):
        home_page_response = self.validate_response(await handle_x_migration(session, headers))
        self.DEFAULT_ROW_INDEX, self.DEFAULT_KEY_BYTES_INDICES = await self.get_indices(
            home_page_response, session, headers)
        self.key = self.get_key(response=home_page_response)
        self.key_bytes = self.get_key_bytes(key=self.key)
        self.animation_key = self.get_animation_key(
            key_bytes=self.key_bytes, response=home_page_response)
        self.home_page_response = home_page_response

    async def get_indices(self, home_page_response, session, headers):
        key_byte_indices = []
        response = self.validate_response(
            home_page_response) or self.home_page_response
        response_str = str(response)

        on_demand_file_url = self._resolve_on_demand_url(response_str)

        if on_demand_file_url:
            on_demand_file_response = await session.request(method="GET", url=on_demand_file_url, headers=headers)
            key_byte_indices_match = INDICES_REGEX.finditer(
                str(on_demand_file_response.text))
            for item in key_byte_indices_match:
                key_byte_indices.append(int(item.group(2)))
        if not key_byte_indices:
            key_byte_indices = await _get_x_web_indices(response_str, session, headers)
        if not key_byte_indices:
            raise Exception("Couldn't get KEY_BYTE indices")
        return key_byte_indices[0], key_byte_indices[1:]

    @staticmethod
    def _resolve_on_demand_url(response_str: str):
        """Resolve the URL of the ``ondemand.s`` JavaScript bundle.

        Twitter has changed the way chunk hashes are embedded in the
        page.  Previously the mapping was a simple key-value pair::

            'ondemand.s': 'HASH'

        The new format uses a numeric *chunk ID* that maps to the name
        ``'ondemand.s'`` in one object, and the hash is stored in a
        separate object keyed by chunk ID::

            {20113: 'ondemand.s', ...}
            {20113: '5888cd7', ...}

        This method tries both approaches and returns the full URL, or
        ``None`` if the bundle cannot be found.
        """
        # Method 1 (legacy): direct 'ondemand.s': 'HASH'
        on_demand_file = ON_DEMAND_FILE_REGEX.search(response_str)
        if on_demand_file:
            return f"https://abs.twimg.com/responsive-web/client-web/ondemand.s.{on_demand_file.group(1)}a.js"

        # Method 2 (current): two-step chunk ID → hash resolution
        chunk_id_match = ON_DEMAND_CHUNK_ID_REGEX.search(response_str)
        if chunk_id_match:
            chunk_id = chunk_id_match.group(1)
            hash_pattern = re.compile(
                rf"""[{{,]{chunk_id}:\s*['|\"]+([a-f0-9]+)['|\"]+""",
                flags=(re.VERBOSE | re.MULTILINE))
            hash_match = hash_pattern.search(response_str)
            if hash_match:
                file_hash = hash_match.group(1)
                return f"https://abs.twimg.com/responsive-web/client-web/ondemand.s.{file_hash}a.js"

        return None

    def validate_response(self, response: bs4.BeautifulSoup):
        if not isinstance(response, bs4.BeautifulSoup):
            raise Exception("invalid response")
        return response

    def get_key(self, response=None):
        response = self.validate_response(response) or self.home_page_response
        # <meta name="twitter-site-verification" content="mentU...+1yPz..../IcNS+......./RaF...R+b"/>
        element = response.select_one("[name='twitter-site-verification']")
        if not element:
            raise Exception("Couldn't get key from the page source")
        return element.get("content")

    def get_key_bytes(self, key: str):
        return list(base64.b64decode(bytes(key, 'utf-8')))

    def get_frames(self, response=None):
        # loading-x-anim-0...loading-x-anim-3
        response = self.validate_response(response) or self.home_page_response
        return response.select("svg[id^='loading-x-anim']")

    def get_2d_array(self, key_bytes: List[Union[float, int]], response, frames: bs4.ResultSet = None):
        frames = frames or self.get_frames(response)
        paths = [frame.select_one('g:first-child path:nth-child(2)') for frame in frames]
        if not paths:
            raise ValueError('X transaction animation frames were not found')
        path = paths[key_bytes[5] % len(paths)]
        if path is None or not path.get('d'):
            raise ValueError('X transaction animation path was not found')

        return [
            [int(value) for value in re.sub(r"[^\d]+", " ", row).split()]
            for row in path['d'][9:].split('C')
        ]

    def solve(self, value, min_val, max_val, rounding: bool):
        result = value * (max_val-min_val) / 255 + min_val
        return math.floor(result) if rounding else round(result, 2)

    def animate(self, frames, target_time):
        # from_color = f"#{''.join(['{:x}'.format(digit) for digit in frames[:3]])}"
        # to_color = f"#{''.join(['{:x}'.format(digit) for digit in frames[3:6]])}"
        # from_rotation = "rotate(0deg)"
        # to_rotation = f"rotate({solve(frames[6], 60, 360, True)}deg)"
        # easing_values = [solve(value, -1 if count % 2 else 0, 1, False)
        #                  for count, value in enumerate(frames[7:])]
        # easing = f"cubic-bezier({','.join([str(value) for value in easing_values])})"
        # current_time = round(target_time / 10) * 10

        from_color = [float(item) for item in [*frames[:3], 1]]
        to_color = [float(item) for item in [*frames[3:6], 1]]
        from_rotation = [0.0]
        to_rotation = [self.solve(float(frames[6]), 60.0, 360.0, True)]
        frames = frames[7:]
        curves = [self.solve(float(item), is_odd(counter), 1.0, False)
                  for counter, item in enumerate(frames)]
        cubic = Cubic(curves)
        val = cubic.get_value(target_time)
        color = interpolate(from_color, to_color, val)
        color = [value if value > 0 else 0 for value in color]
        rotation = interpolate(from_rotation, to_rotation, val)
        matrix = convert_rotation_to_matrix(rotation[0])
        # str_arr = [format(int(round(color[i])), '02x') for i in range(len(color) - 1)]
        # str_arr = [format(int(round(color[i])), 'x') for i in range(len(color) - 1)]
        str_arr = [format(round(value), 'x') for value in color[:-1]]
        for value in matrix:
            rounded = round(value, 2)
            if rounded < 0:
                rounded = -rounded
            hex_value = float_to_hex(rounded)
            str_arr.append(f"0{hex_value}".lower() if hex_value.startswith(
                ".") else hex_value if hex_value else '0')
        str_arr.extend(["0", "0"])
        animation_key = re.sub(r"[.-]", "", "".join(str_arr))
        return animation_key

    def get_animation_key(self, key_bytes, response):
        total_time = 4096
        # row_index, frame_time = [key_bytes[2] % 16, key_bytes[12] % 16 * (key_bytes[14] % 16) * (key_bytes[7] % 16)]
        # row_index, frame_time = [key_bytes[2] % 16, key_bytes[2] % 16 * (key_bytes[42] % 16) * (key_bytes[45] % 16)]

        row_index = key_bytes[self.DEFAULT_ROW_INDEX] % 16
        frame_time = reduce(lambda num1, num2: num1*num2,
                            [key_bytes[index] % 16 for index in self.DEFAULT_KEY_BYTES_INDICES])
        arr = self.get_2d_array(key_bytes, response)
        frame_row = arr[row_index]

        target_time = float(frame_time) / total_time
        animation_key = self.animate(frame_row, target_time)
        return animation_key

    def generate_transaction_id(self, method: str, path: str, response=None, key=None, animation_key=None, time_now=None):
        time_now = time_now or math.floor(
            (time.time() * 1000 - 1682924400 * 1000) / 1000)
        time_now_bytes = [(time_now >> (i * 8)) & 0xFF for i in range(4)]
        key = key or self.key or self.get_key(response)
        key_bytes = self.get_key_bytes(key)
        animation_key = animation_key or self.animation_key or self.get_animation_key(
            key_bytes, response)
        # hash_val = hashlib.sha256(f"{method}!{path}!{time_now}bird{animation_key}".encode()).digest()
        hash_val = hashlib.sha256(
            f"{method}!{path}!{time_now}{self.DEFAULT_KEYWORD}{animation_key}".encode()).digest()
        # hash_bytes = [int(hash_val[i]) for i in range(len(hash_val))]
        hash_bytes = list(hash_val)
        random_num = random.randint(0, 255)
        bytes_arr = [*key_bytes, *time_now_bytes, *
                     hash_bytes[:16], self.ADDITIONAL_RANDOM_NUMBER]
        out = bytearray(
            [random_num, *[item ^ random_num for item in bytes_arr]])
        return base64_encode(out).strip("=")
