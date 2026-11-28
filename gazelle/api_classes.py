from __future__ import annotations

import time
import base64
import logging
from collections import deque

import requests
from requests.exceptions import JSONDecodeError

from core import tp_text
from gazelle.torrent_info import TorrentInfo
from gazelle.tracker_data import TR


class RequestFailure(Exception):
    pass


report = logging.getLogger('tr.api')


class BaseApi:
    def __init__(self, tracker: TR, key: str):
        self.tr = tracker
        self.url = self.tr.site
        self.session = requests.Session()
        self.last_x_reqs = deque([.0], maxlen=self.tr.req_limit)
        self.session.headers.update({"Authorization": key})
        self._account_info = None

    def _rate_limit(self):
        t = time.time() - self.last_x_reqs[0]
        if t <= 10:
            time.sleep(10 - t)


    @property
    def announce(self):
        return self.tr.tracker.format(**self.account_info)

    @property
    def account_info(self) -> dict:
        if not self._account_info:
            r = self.request('index')
            self._account_info = {k: r[k] for k in ('authkey', 'passkey', 'id', 'username')}

        return self._account_info

    def request(self, action: str, data=None, files=None, **kwargs) -> dict | bytes:
        url = self.url + 'ajax.php'
        report.debug(f'{self.tr.name} {action} {kwargs}')
        kwargs.update(action=action)
        req_method = 'POST' if data or files else 'GET'

        self._rate_limit()
        r = self.session.request(req_method, url, params=kwargs, data=data, files=files)
        self.last_x_reqs.append(time.time())

        try:
            r_dict = r.json()
        except JSONDecodeError:
            if 'application/x-bittorrent' in r.headers['content-type']:
                return r.content
            else:
                raise RequestFailure(f'no json, no torrent. {r.status_code}')

        status = r_dict.get('status')
        if status == 'success':
            return r_dict['response']
        elif status == 'failure':
            raise RequestFailure(r_dict['error'])

        raise RequestFailure(r_dict)

    def upload(self, data: dict, files: list):
        r = self.request('upload', data=data, files=files)
        return r.get('groupId') or r['groupid'], r.get('torrentId') or r['torrentid'], r['newgroup']

    def get_riplog(self, tor_id: int, log_id: int):
        r = self.request('riplog', id=tor_id, logid=log_id)
        return base64.b64decode(r['log'])

    def torrent_info(self, **kwargs) -> TorrentInfo:
        r = self.request('torrent', **kwargs)
        return TorrentInfo(r, self.tr)


class RedApi(BaseApi):
    def __init__(self, key=None):
        super().__init__(TR.RED, key)
        self._img_auth = None

    def upload(self, data: dict, files: list):
        try:
            unknown = data.pop('unknown')
        except KeyError:
            unknown = False

        group_id, torrent_id, newgroup = super().upload(data, files)

        if unknown:
            try:
                self.request('torrentedit', id=torrent_id, data={'unknown': True})
                report.info(tp_text.upl_to_unkn)
            except (RequestFailure, requests.HTTPError) as e:
                report.warning(f'{tp_text.edit_fail}{str(e)}')

        return group_id, torrent_id, newgroup

    @property
    def img_auth(self):
        if not self._img_auth:
            self.new_img_auth()
        return self._img_auth

    def new_img_auth(self):
        self._img_auth = self.request('imgauth')

    def dl_img(self, img_url: str) -> bytes | None:
        for i in range(2):
            r = requests.get(img_url, params=self.img_auth)
            if r.status_code == 200 and r.headers['content-type'].startswith('image'):
                return r.content
            elif r.status_code == 403:
                self.new_img_auth()
        return None


class OpsApi(BaseApi):
    def __init__(self, key=None):
        super().__init__(TR.OPS, f"token {key}")



def sleeve(trckr: TR, **kwargs) -> RedApi | OpsApi:
    api_map = {
        TR.RED: RedApi,
        TR.OPS: OpsApi
    }
    return api_map[trckr](**kwargs)
