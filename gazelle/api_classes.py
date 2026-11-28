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
        self.session.headers.update({"Authorization": key})
        self._account_info = None

    def _rate_limit(self, action: str):
        raise NotImplementedError

    def _limit_update(self, r_dict: dict, now: float):
        raise NotImplementedError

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

        self._rate_limit(action)
        while True:
            r = self.session.request(req_method, url, params=kwargs, data=data, files=files)
            now = time.time()
            if r.status_code == 429:
                slptime = int(r.headers['retry-after'])
                time.sleep(slptime)
                continue
            else:
                break
        try:
            r_dict = r.json()
        except JSONDecodeError:
            if 'application/x-bittorrent' in r.headers['content-type']:
                return r.content
            else:
                raise RequestFailure(f'no json, no torrent. {r.status_code}')
        self._limit_update(r_dict, now)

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
        self.last_x_reqs = deque([.0], maxlen=self.tr.req_limit)

    def _rate_limit(self, action):
        t = time.time() - self.last_x_reqs[0]
        if t <= 10:
            time.sleep(10 - t)

    def _limit_update(self, r_dict, now: float):
        self.last_x_reqs.append(now)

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
        self.balance = 60000
        self.expire = 0.0
        self._costs = None

    @property
    def costs(self):
        if self._costs is None:
            while True:
                r = self.session.get(self.url + 'ajax.php?action=endpoint')
                if r.status_code == 429:
                    slptime = int(r.headers['retry-after'])
                    time.sleep(slptime)
                    continue
                else:
                    break

            j = r.json()
            assert j['status'] == 'success'
            self.balance = j['info']['balance']
            self.expire = time.time() + j['info']['ttl']
            costs = {}
            for endpoint_dict in j['response']:
                costs[endpoint_dict['endpoint']] = endpoint_dict['cost']
            self._costs = costs
        return self._costs

    def _rate_limit(self, action):
        cost = self.costs.get(action, 0)
        if not cost:
            return
        time_to_exp = self.expire - time.time()
        if time_to_exp > 0 and self.balance < cost:
            time.sleep(time_to_exp)
        if action == 'download':  # does not return json and does not trigger _limit_update()
            self.balance -= cost

    def _limit_update(self, r_dict, now):
        info = r_dict['info']
        self.balance = info['balance']
        ttl = info['ttl']
        expire = now + ttl
        if expire < self.expire or now > self.expire:
            self.expire = expire


def sleeve(trckr: TR, **kwargs) -> RedApi | OpsApi:
    api_map = {
        TR.RED: RedApi,
        TR.OPS: OpsApi
    }
    return api_map[trckr](**kwargs)
