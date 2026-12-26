import json
import logging

from odoo import api, http
from odoo.exceptions import AccessError, UserError
from odoo.http import request

from ..models.aai_engine import drain

_logger = logging.getLogger(__name__)

GROUP = 'aai_odoo_assistance.group_aai_assistant_user'


def _sse(event):
    """One Server-Sent Event."""
    return f'data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n'.encode()


class AiAssistantController(http.Controller):

    def _check_group(self):
        if not request.env.user.has_group(GROUP):
            raise AccessError('You are not allowed to use the AI Assistant.')

    def _apply_context(self, context):
        """The chat window sends the web client's context: answer for the companies selected in the
        company switcher. Only companies the user belongs to are kept (the rest is ignored)."""
        selected = (context or {}).get('allowed_company_ids') or []
        user_companies = request.env.user.company_ids.ids
        allowed = [cid for cid in selected if isinstance(cid, int) and cid in user_companies]
        if allowed:
            request.update_context(allowed_company_ids=allowed)

    @http.route('/aai_odoo_assistance/chat', type='jsonrpc', auth='user')
    def chat(self, message, conversation_id=None, context=None):
        self._check_group()
        self._apply_context(context)
        try:
            return request.env['aai.assistant'].chat(message, conversation_id)
        except (UserError, AccessError) as e:
            return {'error': str(e)}

    @http.route('/aai_odoo_assistance/chat_stream', type='http', auth='user', methods=['POST'])
    def chat_stream(self, message, conversation_id=None, context=None):
        """Same as ``/chat``, answered as Server-Sent Events so the chat window can show progress:
        ``status`` (what the AI is doing), ``token`` (a piece of the answer), ``reset`` (forget the
        pieces shown so far) and, last, ``done`` with the same result as ``/chat``.

        Posted as a form (with ``csrf_token``); ``context`` is the web client's context as JSON."""
        self._check_group()
        try:
            self._apply_context(json.loads(context) if context else None)
        except ValueError:
            pass
        conversation_id = int(conversation_id) if conversation_id and conversation_id.isdigit() else None
        # Odoo sends the body after this method returned and closed its database cursor:
        # the answer is computed in a cursor of its own, inside the generator
        registry, uid, env_context = request.env.registry, request.env.uid, dict(request.env.context)
        failed = request.env._('Something went wrong. Please try again.')   # translated now: no request in events()

        def events():
            with registry.cursor() as cr:
                env = api.Environment(cr, uid, env_context)
                questions = env['aai.assistant']._chat_stream(message, conversation_id)
                try:
                    while True:
                        try:
                            event = next(questions)
                        except StopIteration as done:
                            result = done.value
                            break
                        yield _sse(event)
                except GeneratorExit:
                    # the chat window was closed: finish anyway, so the answer is stored as with /chat
                    try:
                        drain(questions)
                    except Exception:
                        _logger.exception('AI Assistant: question failed after the chat window was closed')
                    return
                except (UserError, AccessError) as e:
                    result = {'error': str(e)}
                except Exception:
                    _logger.exception('AI Assistant: streamed question failed')
                    cr.rollback()
                    result = {'error': failed}
            # sent once the transaction is committed, so the stored answer is there when shown
            yield _sse(dict(result, type='done'))

        return request.make_response(events(), headers=[
            ('Content-Type', 'text/event-stream; charset=utf-8'),
            ('Cache-Control', 'no-cache'),
            ('X-Accel-Buffering', 'no'),   # nginx: send each event at once
        ])

    @http.route('/aai_odoo_assistance/history', type='jsonrpc', auth='user')
    def history(self, conversation_id=None, context=None):
        """Messages to show when the chat opens.

        - ``conversation_id`` given (e.g. "Open in new tab"): that conversation, if it is the user's own.
        - otherwise: the user's latest conversation, only when "Load Previous Conversation" is enabled
          in the settings; else nothing, so the chat starts fresh.
        """
        self._check_group()
        self._apply_context(context)
        Conversation = request.env['aai.assistant.conversation']
        domain = [('user_id', '=', request.env.uid)]
        conversation = Conversation
        if conversation_id:
            conversation = Conversation.search(domain + [('id', '=', int(conversation_id))], limit=1)
        elif request.env['ir.config_parameter'].sudo().get_param('aai_odoo_assistance.load_history'):
            conversation = Conversation.search(domain, order='id desc', limit=1)
        if not conversation:
            return {'conversation_id': False, 'messages': []}
        messages = conversation.message_ids.filtered(lambda m: m.role in ('user', 'assistant') and m.content)
        return {
            'conversation_id': conversation.id,
            'messages': [m._to_ui() for m in messages],
        }
