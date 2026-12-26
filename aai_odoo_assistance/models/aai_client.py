"""HTTP client for the AAI Square backend.

Every request carries the licence key and this database's UUID. Once the
licence is activated, requests are also signed (HMAC-SHA256 with the secret
returned by the activation) and timestamped, so they cannot be forged or replayed.
"""
import hashlib
import hmac
import json
import logging
import platform
import secrets
import time

import requests

from odoo import _, api, models, release
from odoo.modules.module import get_manifest
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

DEFAULT_BACKEND_URL = 'https://odoo.aaisquare.com/assistance-backend'
TIMEOUT = 90

PARAM_KEY = 'aai_odoo_assistance.license_key'
PARAM_SECRET = 'aai_odoo_assistance.client_secret'
PARAM_URL = 'aai_odoo_assistance.backend_url'
PARAM_STATUS = 'aai_odoo_assistance.license_status'

# streamed events shown while the backend works; any other event type is its final reply
PROGRESS_EVENTS = ('status', 'token', 'reset')


class AaiClient(models.AbstractModel):
    _name = 'aai.client'
    _description = 'AAI Square Backend Client'

    # ---------------------------------------------------------------- settings

    def _params(self):
        return self.env['ir.config_parameter'].sudo()

    def _backend_url(self):
        return (self._params().get_str(PARAM_URL) or DEFAULT_BACKEND_URL).rstrip('/')

    def _license_key(self):
        return (self._params().get_str(PARAM_KEY) or '').strip()

    @api.model
    def _is_activated(self):
        """Activated = an administrator clicked "Activate" and the backend accepted the key
        (it returned a signing secret). Until then the chat window and the app menu are hidden."""
        return bool(self._params().get_str(PARAM_SECRET))

    def _odoo_info(self):
        params = self._params()
        return {
            'db_uuid': params.get_str('database.uuid'),
            'base_url': params.get_str('web.base.url'),
            'odoo_version': release.version,
            # read from __manifest__.py, so it always matches the installed branch (17.0 / 18.0 / 19.0)
            'module_version': get_manifest('aai_odoo_assistance').get('version') or '',
            'hostname': platform.node(),
        }

    # ------------------------------------------------------------------- http

    def _post(self, path, payload, signed=True):
        return self._read(self._send(path, payload, signed), signed)

    def _post_stream(self, path, payload):
        """Generator version of ``_post``: asks the backend to stream (Server-Sent Events), yields its
        progress events (``status`` / ``token`` / ``reset``) as they arrive and *returns* its final
        reply (``answer``, ``data_requests``, ``blocked``...), so callers use ``yield from``.
        A backend that does not stream (older version, or an error status) simply replies in JSON."""
        response = self._send(path, payload, True, stream=True)
        with response:
            if 'text/event-stream' not in response.headers.get('Content-Type', ''):
                return self._read(response, True)
            try:
                for raw in response.iter_lines():
                    line = raw.decode('utf-8')   # bytes: requests would guess Latin-1 for this content type
                    if not line.startswith('data:'):
                        continue
                    event = json.loads(line[5:])
                    if event.get('type') in PROGRESS_EVENTS:
                        yield event
                    else:
                        return event
            except (requests.RequestException, ValueError) as e:
                _logger.warning('AAI backend stream interrupted (%s): %s', path, e)
        raise UserError(_('The AI service cannot be reached right now. Please try again in a moment.'))

    def _send(self, path, payload, signed, stream=False):
        key = self._license_key()
        if not key:
            raise UserError(_('The AI Assistant is not activated. An administrator must enter the licence key '
                              'in Settings > AI Assistant.'))
        # random nonce: every request (and so its signature) is unique, even two identical requests in the
        # same second, so the backend's replay protection never refuses a legitimate repeat
        body = json.dumps(dict(payload, nonce=secrets.token_hex(8)), default=str, separators=(',', ':'))
        timestamp = str(int(time.time()))
        headers = {
            'Content-Type': 'application/json',
            'X-AAI-License': key,
            'X-AAI-Database': self._params().get_str('database.uuid') or '',
            'X-AAI-Timestamp': timestamp,
            # server name: lets the backend notice one licensed database running on two servers
            'X-AAI-Instance': platform.node()[:100],
        }
        if signed:
            # no automatic activation: an administrator activates explicitly in Settings (that is also
            # when the installation is registered on the AAI Square side)
            secret = self._params().get_str(PARAM_SECRET)
            if not secret:
                raise UserError(_('The AI Assistant is not activated. An administrator must click "Activate" '
                                  'in Settings > AI Assistant.'))
            headers['X-AAI-Signature'] = hmac.new(
                secret.encode(), f'{timestamp}.{body}'.encode(), hashlib.sha256).hexdigest()
        if stream:
            headers['Accept'] = 'text/event-stream'
        url = self._backend_url() + path
        try:
            # with stream, TIMEOUT is the longest wait between two pieces, not for the whole answer
            return requests.post(url, data=body.encode(), headers=headers, timeout=TIMEOUT, stream=stream)
        except requests.RequestException as e:
            _logger.warning('AAI backend unreachable (%s): %s', url, e)
            raise UserError(_('The AI service cannot be reached right now. Please try again in a moment.'))

    def _read(self, response, signed):
        """The backend's JSON reply; its error message raised as a UserError."""
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code >= 400:
            message = data.get('message') or data.get('detail') or _('AI service error (%s).', response.status_code)
            message = message if isinstance(message, str) else json.dumps(message)
            if signed and response.status_code == 401 and 'already received' not in message:
                # the AAI service does not know this activation any more (installation removed, new secret,
                # licence changed...): forget it here too, so Settings shows "Activate" again
                self._forget_activation(message)
            raise UserError(message)
        return data

    def _forget_activation(self, message):
        """Clear the local activation in its own transaction: the UserError raised next rolls back the
        current one, which would otherwise undo this."""
        _logger.warning('AAI service rejected the activation of this database: %s', message)
        with self.env.registry.cursor() as cr:
            params = self.env(cr=cr)['ir.config_parameter'].sudo()
            params.set_str(PARAM_SECRET, False)
            params.set_str(PARAM_STATUS, json.dumps({'status': 'inactive', 'message': message,
                                                       'checked_at': int(time.time())}))
        self.env.transaction.invalidate_ormcache('default')   # hide the app menu again

    # -------------------------------------------------------------- licence

    def activate(self):
        """Register this database with the licence key. Returns the backend's status dict."""
        payload = dict(self._odoo_info(), company_name=self.env.company.name)
        data = self._post('/v1/activate', payload, signed=False)
        params = self._params()
        if data.get('client_secret'):
            params.set_str(PARAM_SECRET, data['client_secret'])
        self._store_status(data)
        # the app menu is shown / hidden depending on the activation: rebuild the cached menus
        self.env.transaction.invalidate_ormcache('default')
        return data

    def status(self):
        data = self._post('/v1/status', self._odoo_info())
        self._store_status(data)
        return data

    def _store_status(self, data):
        status = {k: data.get(k) for k in ('status', 'message', 'plan', 'valid_until', 'questions_left', 'company')}
        status['checked_at'] = int(time.time())
        self._params().set_str(PARAM_STATUS, json.dumps(status))

    # ------------------------------------------------------------------- chat

    # Generators: they yield the progress events when ``stream`` is set (nothing otherwise) and return
    # the backend's reply. Use ``reply = yield from client.chat(...)``.

    def chat(self, payload, stream=False):
        return (yield from self._ask('/v1/chat', dict(payload, odoo=self._odoo_info()), stream))

    def chat_continue(self, session, results, stream=False):
        return (yield from self._ask('/v1/chat/continue', {'session': session, 'results': results}, stream))

    def _ask(self, path, payload, stream):
        if stream:
            return (yield from self._post_stream(path, payload))
        return self._post(path, payload)
