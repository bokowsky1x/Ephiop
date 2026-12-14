import asyncio
from contextlib import closing
import json
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
from telethon.tl.types import MessageEntityBlockquote, MessageEntityMentionName, PeerChannel

import test_features as fixtures
from ai_assistant import AIAssistant, WITHDRAWAL_METHOD_REPLY, policy
from ai_engine import AnalysisError, analysis_resources, analyze, ask, failure_message, fingerprint, image_content, redact, schema
from ai_health import checks, telegram_checks
from ai_knowledge import ingest, source_url_allowed, verified_facts, VisibleText
from models import Account, AIAgent, AIDecision, AIFact, AIFactHistory, AIMessage, AIModerationRule, AIUserContext, db


def message(message_id=1, text='Hi', **kwargs):
    data = dict(id=message_id, raw_text=text, text=text, out=False, photo=None, document=None, reply_to_msg_id=None, mentioned=False)
    data.update(kwargs)
    return SimpleNamespace(**data)


def decision_result(**kwargs):
    data = dict(language='ENGLISH', intent='GREETING', confidence=0.99, action='REPLY', classification='SAFE',
                reply='Hello!', reason='Initial greeting', fact_ids=[], rule_ids=[])
    data.update(kwargs)
    return data


def routing_result(**kwargs):
    return {key: value for key, value in decision_result(**kwargs).items() if key not in ('reply', 'fact_ids')}


class AgentClient:
    def __init__(self):
        self._self_id = 777
        self.messages = {}
        self.sent = []
        self.deleted = []
        self.can_delete = True

    def is_connected(self):
        return True

    async def get_messages(self, chat, ids=None, limit=None):
        if isinstance(ids, list):
            return [self.messages.get(item) for item in ids]
        if ids is not None:
            return self.messages.get(ids)
        return list(self.messages.values())[:limit]

    async def send_message(self, chat, text, **kwargs):
        self.sent.append((chat, text, kwargs))
        return message(1000 + len(self.sent), text, out=True)

    async def get_permissions(self, chat, user):
        return SimpleNamespace(delete_messages=self.can_delete, is_admin=user == 'me', is_creator=False)

    async def delete_messages(self, chat, ids, **kwargs):
        self.deleted.extend(ids)
        return []


class AssistantTests(unittest.TestCase):
    setUp = fixtures.FeaturesTest.setUp
    tearDown = fixtures.FeaturesTest.tearDown

    def setup_agent(self, **kwargs):
        self.app.config['OPENAI_API_KEY'] = 'test-only-no-network'
        self.telegram = AgentClient()
        self.manager.clients[self.account_id] = self.telegram
        self.assistant = AIAssistant(self.manager)
        self.manager.ai_assistant = self.assistant
        data = dict(account_id=self.account_id, name='Test assistant', chat_id='-100123', channel_id='-100456',
                    mode='OBSERVE', consent=True, community_replies=True)
        data.update(kwargs)
        self.agent = AIAgent(**data)
        db.session.add(self.agent)
        db.session.commit()
        self.agent_created_at = self.agent.created_at.isoformat()
        self.client.get('/assistant/')
        with self.client.session_transaction() as state:
            self.csrf = state['assistant_csrf']

    def event(self, msg=None, user_id=22, chat_id=-100123):
        msg = msg or message()
        if not hasattr(msg, 'sender_id'):
            msg.sender_id = user_id
        self.telegram.messages[msg.id] = msg
        return SimpleNamespace(message=msg, sender_id=user_id, chat_id=chat_id, is_private=False,
                               get_reply_message=AsyncMock(return_value=message(99, 'Official post context')))

    def handle(self, event=None, result=None):
        with patch('ai_assistant.analyze', new=AsyncMock(return_value=result or decision_result())) as ai:
            handled = asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event or self.event()))
        db.session.expire_all()
        return handled, ai

    def latest(self):
        return AIDecision.query.order_by(AIDecision.id.desc()).first()

    def fact(self, **kwargs):
        data = dict(agent_id=self.agent.id, source_key='test', source_url='https://betjam.com/aa/rules',
                    title='Official reference', summary='The published event has finished.', status='FINISHED',
                    approved=True, verified_at=datetime.utcnow())
        data.update(kwargs)
        fact = AIFact(**data)
        db.session.add(fact)
        db.session.commit()
        return fact

    def form(self, **kwargs):
        data = dict(csrf_token=self.csrf, name='Test assistant', account_id=str(self.account_id), chat_id='-100123',
                    channel_id='-100456', mode='OBSERVE', consent='on', community_replies='on', support_router='on',
                    information='on', scam_detection='on', reply_confidence='0.7', moderation_confidence='0.9',
                    vision_confidence='0.93', chat_cooldown='45', user_cooldown='120', intent_cooldown='300', fact_max_age_hours='72')
        data.update(delete_personal_data='on', delete_payment_data='on', delete_identity_documents='on')
        data.update(kwargs)
        return data

    def test_missing_analysis_resource_reports_filename_before_api(self):
        with patch('ai_engine.Path.read_text', side_effect=FileNotFoundError('private server path')):
            with self.assertRaisesRegex(AnalysisError, 'prompts/assistant_system.txt') as failure:
                analysis_resources()
            self.assertNotIn('private server path', str(failure.exception))
        with patch('ai_engine.Path.read_text', side_effect=['instructions', FileNotFoundError()]):
            with self.assertRaisesRegex(AnalysisError, 'data/ethiopia_slang.json'):
                analysis_resources()

    def test_invalid_analysis_resources_fail_closed(self):
        for values in (['', '{}'], ['instructions', 'bad json'], ['instructions', '[]'], ['instructions', '{"word": 1}']):
            with patch('ai_engine.Path.read_text', side_effect=values):
                with self.assertRaises(AnalysisError):
                    analysis_resources()

    def test_docker_includes_only_required_dictionary(self):
        from pathlib import Path
        rules = (Path(__file__).parents[1] / '.dockerignore').read_text().splitlines()
        self.assertNotIn('data/', rules)
        self.assertIn('data/*', rules)
        self.assertGreater(rules.index('!data/ethiopia_slang.json'), rules.index('data/*'))

    def test_delete_requires_csrf_confirmation_and_off(self):
        self.setup_agent()
        endpoint = f'/assistant/{self.agent.id}/delete'
        self.assertEqual(self.client.post(endpoint, data={'confirm_delete': 'on'}).status_code, 400)
        self.client.post(endpoint, data={'csrf_token': self.csrf})
        self.assertEqual(AIAgent.query.count(), 1)
        self.client.post(endpoint, data={'csrf_token': self.csrf, 'confirm_delete': 'on'})
        self.assertEqual(AIAgent.query.count(), 1)
        self.assertEqual(self.client.get(endpoint).status_code, 405)

    def test_delete_cleans_dependencies_and_allows_new_assignment(self):
        self.setup_agent(mode='OFF')
        agent_id = self.agent.id
        fact = self.fact()
        closing = self.fact(source_key='closing', related_id=fact.id)
        db.session.add(AIFactHistory(fact_id=fact.id, snapshot={'status': 'ACTIVE'}))
        db.session.add(AIFactHistory(fact_id=closing.id, snapshot={'status': 'FINISHED'}))
        db.session.add(AIMessage(agent_id=agent_id, message_id=1, fingerprint='abc'))
        db.session.add(AIUserContext(agent_id=agent_id, user_id='22'))
        db.session.add(AIDecision(agent_id=agent_id, message_id=1, fingerprint='abc', agent_revision=0, knowledge_revision=0, state='REVIEW'))
        db.session.commit()
        # Production can enforce foreign keys; deletion order must work there too.
        db.session.execute(db.text('PRAGMA foreign_keys=ON'))
        self.client.post(f'/assistant/{agent_id}/delete', data={'csrf_token': self.csrf, 'confirm_delete': 'on', 'agent_created_at': self.agent_created_at})
        db.session.expire_all()
        for model in (AIAgent, AIDecision, AIMessage, AIUserContext, AIFact, AIFactHistory):
            self.assertEqual(model.query.count(), 0, model.__name__)
        self.assertIsNotNone(db.session.get(Account, self.account_id))
        self.assertFalse(self.telegram.sent)
        self.assertFalse(self.telegram.deleted)
        self.client.post('/assistant/add', data=self.form(mode='OFF'))
        self.assertEqual(AIAgent.query.count(), 1)

    def test_delete_blocks_inflight_analysis_and_actions(self):
        self.setup_agent(mode='OFF')
        decision = AIDecision(agent_id=self.agent.id, message_id=1, fingerprint='abc', agent_revision=0, knowledge_revision=0)
        db.session.add(decision)
        db.session.commit()
        for state in ('ANALYZING', 'RUNNING'):
            decision.state = state
            db.session.commit()
            self.client.post(f'/assistant/{self.agent.id}/delete', data={'csrf_token': self.csrf, 'confirm_delete': 'on', 'agent_created_at': self.agent_created_at})
            self.assertEqual(AIAgent.query.count(), 1)
            self.assertEqual(AIDecision.query.count(), 1)

    def test_delete_uses_manager_lock(self):
        self.setup_agent(mode='OFF')
        self.manager.loop = object()
        try:
            with patch('web.routes.assistant.run', side_effect=lambda coroutine, **kwargs: asyncio.run(coroutine)):
                response = self.client.post(f'/assistant/{self.agent.id}/delete', data={'csrf_token': self.csrf, 'confirm_delete': 'on', 'agent_created_at': self.agent_created_at})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(AIAgent.query.count(), 0)
        finally:
            self.manager.loop = None

    def test_stale_delete_form_cannot_remove_new_assignment(self):
        self.setup_agent(mode='OFF')
        self.client.post(f'/assistant/{self.agent.id}/delete', data={
            'csrf_token': self.csrf, 'confirm_delete': 'on', 'agent_created_at': 'old assignment'})
        self.assertEqual(AIAgent.query.count(), 1)

    def test_stale_review_form_cannot_execute_recreated_decision(self):
        self.setup_agent(mode='ASSIST')
        self.handle()
        decision = self.latest()
        self.client.post(f'/assistant/decisions/{decision.id}', data={
            'csrf_token': self.csrf, 'action': 'REPLY', 'confirm': 'on', 'decision_created_at': 'old decision'})
        self.assertFalse(self.telegram.sent)
        with self.assertRaisesRegex(AnalysisError, 'Решение изменилось'):
            asyncio.run(self.assistant.execute(decision.id, 'REPLY', created_at='old decision'))
        self.assertFalse(self.telegram.sent)

    def test_queued_event_cannot_run_under_recreated_assignment(self):
        self.setup_agent(mode='AUTO')
        from web.routes.assistant import delete_assignment
        agent_id = self.agent.id
        async def recreate():
            lock = self.assistant.locks[agent_id]
            await lock.acquire()
            pending = asyncio.create_task(self.assistant.handle_message(self.account_id, self.telegram, self.event()))
            await asyncio.sleep(0)
            self.agent.mode = 'OFF'
            db.session.commit()
            delete_assignment(agent_id)
            db.session.add(AIAgent(id=agent_id, account_id=self.account_id, chat_id='-100123', name='New agent',
                                   mode='AUTO', consent=True, community_replies=True))
            db.session.commit()
            lock.release()
            await pending
        with patch('ai_assistant.analyze', new=AsyncMock()) as ai:
            asyncio.run(recreate())
        ai.assert_not_awaited()
        self.assertEqual(AIDecision.query.count(), 0)

    def test_existing_database_gets_category_defaults_without_enabling_delete(self):
        self.setup_agent(mode='OFF', allow_delete=False)
        from pathlib import Path
        import sqlite3
        from config import Config
        from web.app import create_app
        agent_id = self.agent.id
        with db.engine.begin() as connection:
            for name in ('delete_personal_data', 'delete_payment_data', 'delete_identity_documents'):
                connection.execute(db.text(f'ALTER TABLE ai_agents DROP COLUMN {name}'))
        legacy = Path(self.temp.name) / 'legacy.sqlite'
        with db.engine.connect() as connection, closing(sqlite3.connect(legacy)) as destination:
            connection.connection.driver_connection.backup(destination)
        with patch.object(Config, 'DATABASE_URL', 'sqlite:///' + legacy.as_posix()):
            migrated_app = create_app()
        with migrated_app.app_context():
            agent = db.session.get(AIAgent, agent_id)
            self.assertTrue(agent.delete_personal_data)
            self.assertTrue(agent.delete_payment_data)
            self.assertTrue(agent.delete_identity_documents)
            self.assertFalse(agent.allow_delete)
            db.session.remove()
            db.engine.dispose()

    def test_unselected_sensitive_categories_warn_instead_of_delete(self):
        self.setup_agent(mode='AUTO', allow_delete=True)
        for classification, flag in [('PERSONAL_DATA', 'delete_personal_data'), ('PAYMENT_DATA', 'delete_payment_data'), ('IDENTITY_DOCUMENT', 'delete_identity_documents')]:
            setattr(self.agent, flag, False)
            db.session.commit()
            self.handle(self.event(message(AIDecision.query.count() + 1)), decision_result(classification=classification, action='DELETE'))
            self.assertEqual(self.latest().action, 'WARN')
            self.assertEqual(self.latest().state, 'SENT')
            self.assertFalse(self.telegram.deleted)
            self.agent.last_reply_at = None
            AIUserContext.query.delete()
            setattr(self.agent, flag, True)
            db.session.commit()

    def test_category_settings_save_and_render(self):
        self.setup_agent()
        form = self.form()
        form.pop('delete_payment_data')
        self.client.post(f'/assistant/{self.agent.id}', data=form)
        db.session.expire_all()
        self.assertFalse(self.agent.delete_payment_data)
        self.assertTrue(self.agent.delete_personal_data)
        page = self.client.get(f'/assistant/{self.agent.id}?tab=settings').get_data(as_text=True)
        self.assertNotIn('Категории автоудаления', page)
        moderation = self.client.get(f'/assistant/{self.agent.id}?tab=moderation').get_data(as_text=True)
        self.assertIn('Категории автоудаления', moderation)
        self.assertIn('Удалить назначение ассистента', page)
        self.assertNotIn('test-only-no-network', page)

    def test_workspace_groups_tools_and_prefills_sandbox(self):
        self.setup_agent(mode='ASSIST')
        path = f'/assistant/{self.agent.id}'
        digest = 'message-snapshot'
        decision = AIDecision(agent_id=self.agent.id, message_id=42, fingerprint=digest,
                              agent_revision=0, knowledge_revision=0, state='REVIEW',
                              intent='DEPOSIT_PROBLEM', action='REPLY', reply='Contact support.', has_image=True)
        rule = AIModerationRule(agent_id=self.agent.id, title='Инвестиционный спам',
                                example='Гарантирую доход, напишите в личку.', guidance='Призыв вложить деньги.',
                                action='DELETE_BAN', enabled=True)
        db.session.add_all([decision, AIMessage(agent_id=self.agent.id, message_id=42, fingerprint=digest,
                                               text='<script>demo</script>'), rule])
        db.session.commit()
        review = self.client.get(path).get_data(as_text=True)
        self.assertIn('На проверке', review)
        self.assertIn('Предложенный ответ', review)
        self.assertIn('&lt;script&gt;demo&lt;/script&gt;', review)
        self.assertNotIn('Проверить Telegram', review)
        self.assertIn('Проверить Telegram', self.client.get(path, query_string={'tab': 'diagnostics'}).get_data(as_text=True))
        scenarios = self.client.get(path, query_string={'tab': 'scenarios'}).get_data(as_text=True)
        moderation = self.client.get(path, query_string={'tab': 'moderation'}).get_data(as_text=True)
        self.assertIn('Контакт и шаблоны поддержки', scenarios)
        self.assertNotIn('Новое правило с примером', scenarios)
        self.assertIn('Новое правило с примером', moderation)
        self.assertNotIn('Контакт и шаблоны поддержки', moderation)
        sandbox = self.client.get(path, query_string={'tab': 'examples', 'scenario': 'deposit'}).get_data(as_text=True)
        self.assertIn('Вчера пополнил баланс', sandbox)
        self.assertIn('value="DEPOSIT_PROBLEM" selected', sandbox)
        rule_sandbox = self.client.get(path, query_string={'tab': 'examples', 'rule': rule.id}).get_data(as_text=True)
        self.assertIn(rule.example, rule_sandbox)
        self.assertIn('value="DELETE_BAN" selected', rule_sandbox)
        self.assertEqual(self.telegram.sent, [])

    def test_review_filters_and_displays_only_selected_snapshot(self):
        self.setup_agent(mode='ASSIST')
        agent_id = self.agent.id
        path = f'/assistant/{agent_id}'
        rows = []
        for index, (intent, action, text) in enumerate((
                ('DEPOSIT_PROBLEM', 'REPLY', 'Deposit snapshot'),
                ('COMMUNITY_RULE_VIOLATION', 'DELETE_BAN', 'Moderation snapshot'),
                ('PAYMENT_DATA', 'WARN', '[PRIVATE MESSAGE]')), 1):
            digest = str(index)
            rows.append(AIDecision(agent_id=agent_id, message_id=index, fingerprint=digest,
                                   agent_revision=0, knowledge_revision=0, state='REVIEW',
                                   intent=intent, action=action))
            db.session.add(AIMessage(agent_id=agent_id, message_id=index, fingerprint=digest, text=text))
        db.session.add_all(rows)
        db.session.commit()
        reply = self.client.get(path, query_string={'category': 'replies', 'case': rows[0].id}).get_data(as_text=True)
        self.assertIn('Deposit snapshot', reply)
        self.assertNotIn('Moderation snapshot', reply)
        moderation = self.client.get(path, query_string={'category': 'moderation', 'case': rows[0].id}).get_data(as_text=True)
        self.assertIn('Moderation snapshot', moderation)
        self.assertNotIn('Deposit snapshot', moderation)
        review = self.client.get(path).get_data(as_text=True)
        self.assertIn('Текст скрыт для защиты личных данных', review)
        self.assertNotIn('[PRIVATE MESSAGE]', review)

    def test_advanced_settings_preserve_other_sections_without_auto_confirmation(self):
        self.setup_agent(mode='AUTO', vision=True, allow_ban=True, support_router=True,
                         support_contact='support@example.org')
        path = f'/assistant/{self.agent.id}'
        revision = self.agent.revision
        fields = dict(csrf_token=self.csrf, section='advanced', agent_created_at=self.agent_created_at,
                      agent_revision=str(revision), reply_confidence='0.82', mode='OFF', support_router='')
        page = self.client.get(path, query_string={'tab': 'advanced'}).get_data(as_text=True)
        self.assertNotIn('name="auto_confirm"', page)
        saved = self.client.post(path, data=fields)
        self.assertIn('tab=advanced', saved.location)
        db.session.expire_all()
        self.assertEqual(self.agent.reply_confidence, 0.82)
        self.assertEqual(self.agent.mode, 'AUTO')
        self.assertEqual(self.agent.support_contact, 'support@example.org')
        self.assertTrue(self.agent.vision and self.agent.allow_ban and self.agent.support_router)
        self.assertEqual(self.client.post(path, data=fields).status_code, 200)
        db.session.expire_all()
        self.assertEqual(self.agent.revision, revision + 1)

    def test_connection_requires_auto_confirmation_and_shows_saved_mode(self):
        self.setup_agent()
        path = f'/assistant/{self.agent.id}'
        checked = r'name="auto_confirm"[^>]*\bchecked\b'
        page = self.client.get(path, query_string={'tab': 'settings'}).get_data(as_text=True)
        self.assertIn('name="auto_confirm"', page)
        self.assertNotRegex(page, checked)
        fields = dict(csrf_token=self.csrf, section='settings', agent_created_at=self.agent_created_at,
                      agent_revision=str(self.agent.revision), mode='AUTO', consent='on')
        attempt = self.client.post(path, data=fields)
        self.assertIn('Подтвердите автоматические действия', attempt.get_data(as_text=True))
        db.session.expire_all()
        self.assertEqual(self.agent.mode, 'OBSERVE')
        saved = self.client.post(path, data={**fields, 'auto_confirm': 'on'}, follow_redirects=True)
        self.assertRegex(saved.get_data(as_text=True), checked)
        db.session.expire_all()
        self.assertEqual(self.agent.mode, 'AUTO')
        self.client.post(f'{path}/stop', data={'csrf_token': self.csrf})
        page = self.client.get(path, query_string={'tab': 'settings'}).get_data(as_text=True)
        self.assertNotRegex(page, checked)

    def test_support_form_validates_revision_and_preserves_other_settings(self):
        self.setup_agent(vision=True, allow_ban=True)
        path = f'/assistant/{self.agent.id}/support'
        revision = self.agent.revision
        fields = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at,
                      agent_revision=str(revision), support_router='on', support_contact='support@example.org')
        response = self.client.post(path, data=fields)
        self.assertIn('tab=scenarios#support', response.location)
        db.session.expire_all()
        self.assertEqual(self.agent.support_contact, 'support@example.org')
        self.assertEqual(self.agent.revision, revision + 1)
        self.assertTrue(self.agent.vision and self.agent.allow_ban)
        self.client.post(path, data={**fields, 'support_contact': 'other@example.org'})
        self.client.post(path, data={**fields, 'agent_revision': str(revision + 1), 'support_contact': 'http://example.org'})
        db.session.expire_all()
        self.assertEqual(self.agent.support_contact, 'support@example.org')

    def test_manager_verification_uses_saved_template_for_dm_screenshot(self):
        self.setup_agent(mode='AUTO', vision=True, support_router=False, allow_delete=True, allow_ban=True,
                         fallback_language='RUSSIAN')
        path = f'/assistant/{self.agent.id}'
        page = self.client.get(path, query_string={'tab': 'scenarios'}).get_data(as_text=True)
        self.assertIn('name="manager_verification_text"', page)
        self.assertIn('scenario=manager', page)
        template = 'Перепроверьте контакт у официальной поддержки: help@example.org. Никому не сообщайте коды.'
        saved = self.client.post(path + '/support', data=dict(csrf_token=self.csrf,
            agent_created_at=self.agent_created_at, agent_revision=str(self.agent.revision),
            manager_verification_text=template))
        self.assertIn('tab=scenarios#support', saved.location)
        db.session.expire_all()
        self.assertEqual(self.agent.manager_verification_text, template)
        event = self.event(message(text='Это настоящий менеджер? Он написал в личку.', photo=SimpleNamespace(id=10)))
        result = decision_result(language='RUSSIAN', intent='MANAGER_VERIFICATION',
                                 reply='Да, это точно менеджер.', payment_evidence='OTHER')
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                patch('ai_engine.ask', new=AsyncMock(return_value=result)):
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(self.telegram.sent[0][1], template)
        self.assertEqual(self.telegram.sent[0][2]['reply_to'], 1)
        self.assertFalse(self.telegram.deleted)

    def test_manager_report_uses_default_answer_and_unsafe_suggestion_goes_to_review(self):
        self.setup_agent(mode='AUTO', allow_delete=True, allow_ban=True)
        self.handle(self.event(message(text='Это настоящий менеджер?')),
                    decision_result(language='RUSSIAN', intent='MANAGER_VERIFICATION', reply='Да, это менеджер.'))
        self.assertEqual(self.latest().state, 'SENT')
        self.assertIn('нельзя подтвердить личность менеджера', self.telegram.sent[0][1])
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])
        self.agent.manager_verification_text = 'Проверьте контакт через официальную поддержку.'
        db.session.commit()
        self.handle(self.event(message(2, 'Менеджер написал мне в личку, это мошенник?')),
                    decision_result(intent='MANAGER_VERIFICATION', classification='SCAM', action='DELETE'))
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertFalse(self.telegram.deleted)
        self.assertEqual(len(self.telegram.sent), 1)

    def test_saved_bonus_template_is_used_for_other_bonus_questions(self):
        self.setup_agent(mode='AUTO', fallback_language='RUSSIAN', chat_cooldown=0,
                         user_cooldown=0, intent_cooldown=0)
        path = f'/assistant/{self.agent.id}'
        page = self.client.get(path, query_string={'tab': 'scenarios'}).get_data(as_text=True)
        self.assertIn('name="bonus_help_text"', page)
        self.assertIn('scenario=bonus', page)
        question = decision_result(language='RUSSIAN', intent='BONUS_HELP', reply='Непроверенные условия акции')
        self.handle(self.event(message(1, 'Где посмотреть статус бонуса?')), question)
        self.assertEqual(self.latest().state, 'SENT')
        self.assertIn('Условия конкретного бонуса указаны в правилах акции.', self.telegram.sent[0][1])
        template = 'Условия отыгрыша указаны в официальных правилах акции.'
        response = self.client.post(path + '/support', data=dict(csrf_token=self.csrf,
            agent_created_at=self.agent_created_at, agent_revision=str(self.agent.revision), bonus_help_text=template))
        self.assertIn('tab=scenarios#support', response.location)
        self.handle(self.event(message(2, 'Как активировать бонус?')), question)
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(self.telegram.sent[1][1], template)
        self.assertEqual(self.telegram.sent[1][2]['reply_to'], 2)

    def test_promo_spins_use_only_the_relevant_part_of_the_common_wagering_rule(self):
        self.setup_agent(mode='AUTO', vision=True, fallback_language='RUSSIAN', bonus_help_text='Общий ответ чата')
        result = decision_result(language='RUSSIAN', intent='PROMO_SPINS_WAGERING', reply='Модель придумала вейджер ×50.')
        image_event = self.event(message(1, '', photo=SimpleNamespace(id=10)))
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                patch('ai_engine.ask', new=AsyncMock(return_value={**result, 'payment_evidence': 'GAME_RESULT'})):
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, image_event))
        self.assertEqual(self.latest().state, 'IGNORED')
        question = 'С какого баланса идут ставки для отыгрыша подарочных спинов?'
        answer = 'Для отыгрыша подарочных спинов учитываются ставки с основного баланса.'
        draft = dict(reply=answer, reply_language='RUSSIAN', fact_ids=[])
        with patch('ai_engine.ask', side_effect=[result, draft, {'verdict': 'PASS'}]) as ask:
            event = self.event(message(2, question))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(self.latest().state, 'SENT')
        sent, options = self.telegram.sent[0][1:]
        self.assertEqual(sent, answer)
        self.assertEqual(options['reply_to'], 2)
        _, drafting, verification = [call.args[3] for call in ask.await_args_list]
        self.assertEqual(drafting['message'], question)
        self.assertIn('Пополнение и вывод', drafting['bonus_guidance'])
        self.assertEqual(verification['bonus_guidance'], drafting['bonus_guidance'])
        self.assertNotIn('Общий ответ чата', drafting['bonus_guidance'])

    def test_bonus_deposit_question_uses_activation_guidance_in_participants_language(self):
        self.setup_agent(mode='AUTO', vision=True, fallback_language='RUSSIAN')
        result = decision_result(language='SPANISH', intent='BONUS_DEPOSIT_REQUIREMENT', payment_evidence='OTHER')
        answer = 'Depende de las condiciones de ese bono. El requisito de apuesta no indica si hace falta depositar.'
        event = self.event(message(text='¿Para estos bonos hay que depositar?', photo=SimpleNamespace(id=42)))
        with patch('ai_assistant.image_content', return_value={'type': 'input_image'}), \
                patch('ai_engine.ask', side_effect=[result, dict(reply=answer, reply_language='SPANISH', fact_ids=[]),
                                                   {'verdict': 'PASS'}]) as ask:
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertIn('для активации', ask.await_args_list[1].args[3]['bonus_guidance'])
        self.assertEqual((self.latest().language, self.latest().state), ('SPANISH', 'SENT'))
        self.assertEqual(self.telegram.sent[0][1], answer)

    def test_wagering_reply_with_invented_multiplier_stays_in_review(self):
        self.setup_agent(mode='AUTO')
        result = decision_result(language='RUSSIAN', intent='PROMO_SPINS_WAGERING')
        draft = dict(reply='Вам нужно выполнить вейджер ×50.', reply_language='RUSSIAN', fact_ids=[])
        with patch('ai_engine.ask', side_effect=[result, draft, {'verdict': 'PASS'}]):
            event = self.event(message(text='Как отыгрываются подарочные спины?'))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertFalse(self.telegram.sent)

    def test_saved_russian_bonus_template_is_translated_for_amharic_and_mixed_questions(self):
        template = 'Ставки с основного баланса учитываются при отыгрыше.'
        self.setup_agent(mode='AUTO', fallback_language='AMHARIC', bonus_help_text=template,
                         chat_cooldown=0, user_cooldown=0, intent_cooldown=0)
        db.session.add(AIUserContext(agent_id=self.agent.id, user_id='23', language='RUSSIAN'))
        db.session.commit()
        amharic = 'ከዋናው ቀሪ ሂሳብ የሚደረጉ ውርርዶች ይቆጠራሉ።'
        with patch('ai_engine.ask', new=AsyncMock(return_value={'text': amharic})) as translate:
            for message_id, user, language in ((1, 22, 'AMHARIC'), (2, 23, 'MIXED')):
                question = 'First deposit 200 birr። ከዚያ ያገኘሁትን ጉርሻ እንዴት ማውጣት እችላለሁ?'
                self.handle(self.event(message(message_id, question), user_id=user),
                            decision_result(language=language, intent='BONUS_HELP', reply=''))
                self.assertEqual((self.latest().state, self.latest().language), ('SENT', 'AMHARIC'))
        translate.assert_awaited_once()
        self.assertEqual(translate.call_args.args[3], {'text': template, 'target_language': 'Амхарский'})
        self.assertEqual([item[1] for item in self.telegram.sent], [amharic, amharic])

    def test_vietnamese_question_overrides_russian_fallback_and_sender_memory(self):
        template = 'Условия конкретного бонуса смотрите в правилах акции.'
        self.setup_agent(mode='AUTO', fallback_language='RUSSIAN', bonus_help_text=template,
                         chat_cooldown=0, user_cooldown=0, intent_cooldown=0)
        db.session.add(AIUserContext(agent_id=self.agent.id, user_id='22', language='RUSSIAN'))
        db.session.commit()
        vietnamese = 'Bạn có thể xem điều kiện của khoản thưởng trong thể lệ chương trình.'
        with patch('ai_engine.ask', new=AsyncMock(return_value={'text': vietnamese})) as translate:
            for message_id, question in enumerate(('Tôi xem điều kiện bonus ở đâu?', 'Cho hoi bonus nay co dieu kien gi?'), 1):
                self.handle(self.event(message(message_id, question)),
                            decision_result(language='RUSSIAN', intent='BONUS_HELP'))
                self.assertEqual((self.latest().state, self.latest().language), ('SENT', 'VIETNAMESE'))
        translate.assert_awaited_once()
        self.assertEqual(translate.call_args.args[3], {'text': template, 'target_language': 'Вьетнамский'})
        self.assertEqual([item[1] for item in self.telegram.sent], [vietnamese, vietnamese])
        self.assertEqual(AIUserContext.query.one().language, 'VIETNAMESE')

    def test_vietnamese_translation_in_another_latin_language_stays_in_review(self):
        self.setup_agent(mode='AUTO', fallback_language='RUSSIAN', bonus_help_text='Проверьте правила акции.')
        with patch('ai_engine.ask', new=AsyncMock(side_effect=[
                {'text': 'Check the promotion rules.'}, {'matches_target_language': False}])) as ask:
            self.handle(self.event(message(text='Tôi xem điều kiện bonus ở đâu?')),
                        decision_result(language='ENGLISH', intent='BONUS_HELP'))
        self.assertEqual(ask.call_args.args[1], 'translated_reply_language')
        self.assertEqual((self.latest().state, self.latest().language), ('REVIEW', 'VIETNAMESE'))
        self.assertIn('Язык перевода шаблона не подтверждён', self.latest().result)
        self.assertFalse(self.telegram.sent)

    def test_bonus_template_translation_in_the_wrong_script_stays_in_review(self):
        template = 'Условия отыгрыша указаны в правилах акции.'
        self.setup_agent(mode='AUTO', fallback_language='AMHARIC', bonus_help_text=template)
        with patch('ai_engine.ask', new=AsyncMock(return_value={'text': template})):
            self.handle(self.event(message(text='የጉርሻው ደንብ ምንድን ነው?')),
                        decision_result(language='AMHARIC', intent='BONUS_HELP', reply=''))
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertIn('на другом языке', self.latest().result)
        self.assertFalse(self.telegram.sent)

    def test_subscription_promo_reply_uses_the_code_saved_in_moderation(self):
        self.setup_agent(mode='AUTO', fallback_language='RUSSIAN')
        path = f'/assistant/{self.agent.id}'
        question = 'Какой актуальный промокод за подписку?'
        decision = decision_result(language='RUSSIAN', intent='SUBSCRIPTION_PROMO_CODE', reply='ВЫДУМАННЫЙ')
        _, model = self.handle(self.event(message(1, 'промокод')))
        model.assert_not_awaited()
        self.assertEqual((self.latest().state, self.latest().reply), ('REVIEW', ''))
        self.assertIn('не задан промокод', self.latest().result)
        form = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at, section='moderation',
                    agent_revision=str(self.agent.revision), subscription_promo_code=' Weekly_42 ')
        self.assertIn('tab=moderation', self.client.post(path, data=form).location)
        page = self.client.get(path + '?tab=moderation').get_data(as_text=True)
        self.assertIn('name="subscription_promo_code"', page)
        self.assertIn('value="Weekly_42"', page)
        self.handle(self.event(message(2, question)), decision)
        self.assertEqual(self.latest().state, 'SENT')
        _, text, options = self.telegram.sent[0]
        self.assertIn('промокод за подписку, вот он: <b>Weekly_42</b>', text)
        self.assertIn('Каждую неделю', text)
        self.assertNotIn('ВЫДУМАННЫЙ', text)
        self.assertEqual((options['parse_mode'], options['reply_to']), ('html', 2))

    def test_promo_reply_uses_the_current_sender_language_and_keeps_the_exact_code(self):
        self.setup_agent(mode='AUTO', fallback_language='RUSSIAN', subscription_promo_code='SAVE-42')
        db.session.add(AIUserContext(agent_id=self.agent.id, user_id='22', language='ENGLISH'))
        db.session.commit()
        event = self.event(message(text='¿Cuál es el código promocional por suscripción?'))
        result = decision_result(language='SPANISH', intent='SUBSCRIPTION_PROMO_CODE')
        translation = 'Tu código por suscripción es {KEEP_0}. Consulta nuestro canal de Telegram cada semana.'
        with patch('ai_engine.ask', new=AsyncMock(side_effect=[
                {'text': translation}, {'matches_target_language': True}])) as translate:
            _, model = self.handle(event, result)
        self.assertEqual(model.call_args.args[1]['preferred_language'], 'UNKNOWN')
        template = translate.await_args_list[0].args[3]
        self.assertEqual(template['target_language'], 'Испанский')
        self.assertNotIn(event.message.text, template['text'])
        self.assertIn('<b>SAVE-42</b>', self.telegram.sent[0][1])
        self.assertEqual(self.latest().language, 'SPANISH')
        self.assertEqual(AIUserContext.query.filter_by(agent_id=self.agent.id, user_id='22').one().language, 'SPANISH')

    def test_screenshot_without_caption_uses_the_senders_previous_language(self):
        self.setup_agent(mode='AUTO', vision=True, fallback_language='ENGLISH', bonus_help_text='See the official rules.')
        self.handle(self.event(message(1, 'Скоро пришлю скриншот.')),
                    decision_result(language='RUSSIAN', intent='SIMPLE_REACTION', action='IGNORE'))
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                patch('ai_engine.ask', new=AsyncMock(return_value={'text': 'См. официальные правила.'})):
            _, model = self.handle(self.event(message(2, 'https://example.org', photo=SimpleNamespace(id=10))),
                                   decision_result(language='ENGLISH', intent='BONUS_HELP'))
        self.assertFalse(model.call_args.args[1]['has_user_language_hint'])
        self.assertEqual(self.latest().language, 'RUSSIAN')
        self.assertEqual(self.telegram.sent[0][1], 'См. официальные правила.')

    def test_invalid_translation_goes_to_review_without_sending_in_another_language(self):
        self.setup_agent(mode='AUTO', fallback_language='RUSSIAN', subscription_promo_code='SAVE-42')
        result = decision_result(language='SPANISH', intent='SUBSCRIPTION_PROMO_CODE')
        with patch('ai_engine.ask', new=AsyncMock(return_value={'text': 'Consulta nuestro canal.'})):
            self.handle(self.event(message(text='¿Cuál es el código?')), result)
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertIn('Перевод шаблона не прошёл проверку', self.latest().result)
        self.assertFalse(self.telegram.sent)

    def test_bonus_help_distinguishes_bonus_screenshot_from_game_result_and_payment_record(self):
        self.setup_agent(mode='AUTO', vision=True, chat_cooldown=0, user_cooldown=0, fallback_language='RUSSIAN',
                         bonus_help_text='Сверьте условия в правилах акции.')
        for message_id, (evidence, expected) in enumerate((('GAME_RESULT', 'IGNORED'), ('PAYMENT_RECORD', 'SENT'),
                                                          ('OTHER', 'SENT')), 1):
            with self.subTest(evidence=evidence):
                event = self.event(message(message_id, '#охота' if message_id == 1 else '', photo=SimpleNamespace(id=10)))
                result = decision_result(intent='BONUS_HELP', payment_evidence=evidence, reply='Модель не знает условия')
                with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                        patch('ai_engine.ask', new=AsyncMock(return_value=result)):
                    asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
                self.assertEqual(self.latest().state, expected)
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])
        self.assertEqual(self.telegram.sent[1][1], 'Сверьте условия в правилах акции.')
        self.assertEqual([item[2]['reply_to'] for item in self.telegram.sent], [2, 3])

    def test_health_reports_resources_offline_and_last_failure(self):
        self.setup_agent()
        self.manager.clients.clear()
        self.agent.last_error = 'Test failure'
        with patch('ai_health.analysis_resources', side_effect=AnalysisError('Missing dictionary')):
            result = checks(self.app, self.agent)
        rows = {row['key']: row for row in result['rows']}
        self.assertEqual(rows['connection']['state'], 'error')
        self.assertEqual(rows['resources']['detail'], 'Missing dictionary')
        self.assertEqual(rows['last_error']['detail'], 'Test failure')
        self.assertEqual(rows['key']['state'], 'warning')

    def test_telegram_diagnostics_are_read_only_and_expire(self):
        self.setup_agent(allow_delete=True)
        self.telegram.can_delete = False
        with patch('web.routes.assistant.run', side_effect=lambda coroutine, **kwargs: asyncio.run(coroutine)):
            response = self.client.post(f'/assistant/{self.agent.id}/check', data={'csrf_token': self.csrf})
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as state:
            saved = state['assistant_checks'][str(self.agent.id)]
        result = checks(self.app, self.agent, saved)
        rows = {row['key']: row for row in result['rows']}
        self.assertEqual(rows['membership']['state'], 'ok')
        self.assertEqual(rows['delete_rights']['state'], 'error')
        self.assertFalse(self.telegram.sent)
        self.assertFalse(self.telegram.deleted)
        saved['at'] = (datetime.utcnow() - timedelta(minutes=6)).isoformat()
        self.assertIsNone(checks(self.app, self.agent, saved)['checked_at'])
        saved['at'] = datetime.utcnow().isoformat()
        saved['revision'] += 1
        self.assertIsNone(checks(self.app, self.agent, saved)['checked_at'])

    def test_telegram_diagnostics_never_show_raw_error_data(self):
        client = SimpleNamespace(get_permissions=AsyncMock(side_effect=RuntimeError('secret payment details')), get_messages=AsyncMock())
        rows = asyncio.run(telegram_checks(client, '-100123', '', True))
        self.assertEqual(rows[0]['state'], 'error')
        self.assertNotIn('secret', rows[0]['detail'])

    def test_off_and_unassigned_chats_do_not_call_ai(self):
        self.setup_agent(mode='OFF')
        handled, ai = self.handle()
        self.assertFalse(handled)
        ai.assert_not_awaited()
        self.assertEqual(AIDecision.query.count(), 0)

    def test_observe_analyzes_reply_context_without_actions(self):
        self.setup_agent()
        event = self.event(message(reply_to_msg_id=99))
        handled, ai = self.handle(event)
        self.assertTrue(handled)
        self.assertEqual(self.latest().state, 'OBSERVED')
        self.assertEqual(ai.call_args.args[1]['reply_to']['text'], 'Official post context')
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.telegram.deleted, [])

    def test_assist_queues_and_requires_confirmation(self):
        self.setup_agent(mode='ASSIST')
        self.handle()
        decision = self.latest()
        self.assertEqual(decision.state, 'REVIEW')
        response = self.client.post(f'/assistant/decisions/{decision.id}', data={'csrf_token': self.csrf, 'action': 'REPLY', 'decision_created_at': decision.created_at.isoformat()})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.telegram.sent)
        with patch('web.routes.assistant.run', side_effect=lambda coroutine, **kwargs: asyncio.run(coroutine)):
            self.client.post(f'/assistant/decisions/{decision.id}', data={'csrf_token': self.csrf, 'action': 'REPLY', 'confirm': 'on', 'decision_created_at': decision.created_at.isoformat()})
        db.session.expire_all()
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(len(self.telegram.sent), 1)

    def test_auto_greeting_only_once_and_duplicate_event_is_not_reanalyzed(self):
        self.setup_agent(mode='AUTO', chat_cooldown=10, user_cooldown=10, intent_cooldown=10)
        event = self.event()
        self.handle(event)
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(AIUserContext.query.one().greeted, True)
        _, ai = self.handle(event)
        ai.assert_not_awaited()
        self.handle(self.event(message(2)))
        self.assertEqual(self.latest().state, 'IGNORED')
        self.assertEqual(len(self.telegram.sent), 1)

    def test_dialogue_uses_direct_triggers_and_remembers_own_exchange(self):
        self.setup_agent(mode='AUTO', community_replies=False, dialogue_enabled=True,
                         dialogue_alias='Бендер', dialogue_persona='Добрый ретро-робот')
        response = decision_result(intent='CASUAL_CHAT', reply='У меня всегда полный заряд.')
        _, ambient = self.handle(self.event(message(1, 'Бендер классный'), user_id=33), response)
        self.assertFalse(ambient.call_args.args[1]['addressed_to_agent'])
        self.assertEqual(self.latest().state, 'IGNORED')
        _, first = self.handle(self.event(message(2, 'бендер, как сам?')), response)
        self.assertEqual(self.latest().state, 'SENT')
        self.assertTrue(first.call_args.args[1]['addressed_to_agent'])
        self.assertEqual(first.call_args.args[1]['dialogue_persona'], 'Добрый ретро-робот')

        # The ordinary 45/120/300-second limits would suppress this follow-up.
        self.agent.last_reply_at = datetime.utcnow() - timedelta(seconds=6)
        db.session.commit()
        follow_up = self.event(message(1003, 'А как его пополняешь?', reply_to_msg_id=1001))
        follow_up.get_reply_message.return_value = message(1001, self.telegram.sent[0][1], out=True)
        _, second = self.handle(follow_up, response)
        self.assertTrue(second.call_args.args[1]['addressed_to_agent'])
        self.assertEqual(second.call_args.args[1]['dialogue_history'], [
            {'role': 'user', 'text': 'бендер, как сам?'},
            {'role': 'assistant', 'text': 'У меня всегда полный заряд.'},
        ])
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(self.telegram.sent[-1][2]['reply_to'], 1003)
        self.handle(self.event(message(1004, 'Бендер, и надолго?', entities=[MessageEntityMentionName(0, 6, 777)])), response)
        self.assertEqual(self.latest().state, 'IGNORED')
        self.assertEqual(len(self.telegram.sent), 2)

    def test_alias_ping_is_answered_without_ai_and_question_without_comma_is_addressed(self):
        import time

        self.setup_agent(mode='AUTO', community_replies=False, dialogue_enabled=True,
                         dialogue_alias='Арни', fallback_language='RUSSIAN')
        self.assistant.analysis_times[self.agent.id].extend([time.monotonic()] * 12)
        _, analyze = self.handle(self.event(message(1, 'Арни!')))
        analyze.assert_not_awaited()
        self.assertEqual(self.latest().state, 'SENT')
        self.assertTrue(self.latest().addressed_to_agent)
        self.assertEqual(self.telegram.sent[0][2]['reply_to'], 1)
        self.assistant.analysis_times[self.agent.id].clear()
        self.agent.last_reply_at = datetime.utcnow() - timedelta(seconds=6)
        db.session.commit()
        _, analyze = self.handle(self.event(message(2, 'арни ты тут?')),
                                 decision_result(language='RUSSIAN', intent='CASUAL_CHAT', reply='Тут!'))
        self.assertTrue(analyze.call_args.args[1]['addressed_to_agent'])
        self.assertEqual(analyze.call_args.args[1]['dialogue_name'], 'Арни')
        self.assertEqual(self.latest().state, 'SENT')

    def test_conversation_and_reply_to_scheduled_post_do_not_address_the_agent(self):
        self.setup_agent(mode='AUTO', community_replies=True, dialogue_enabled=True, dialogue_alias='Арни')
        self.telegram.get_me = AsyncMock(return_value=SimpleNamespace(username='RetroAgent'))
        quoted_handle = '@RetroAgent'
        scheduled_reply = self.event(message(4, 'Какая новость!', reply_to_msg_id=90, mentioned=True))
        scheduled_reply.get_reply_message.return_value = message(90, 'Пост по расписанию', out=True)
        events = (
            self.event(message(1, 'Арни сегодня молчит, а что думаете вы?')),
            self.event(message(2, 'Ссылка в справке https://example.org/@RetroAgent')),
            self.event(message(3, quoted_handle + '\nКто это сказал?',
                               entities=[MessageEntityBlockquote(0, len(quoted_handle))])),
            scheduled_reply,
        )
        for event in events:
            with patch('ai_engine.ask', return_value=decision_result(intent='CASUAL_CHAT')) as ask:
                asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
            ask.assert_awaited_once()
            self.assertFalse(ask.call_args.args[3]['addressed_to_agent'])
            self.assertEqual(self.latest().state, 'IGNORED')
        self.assertFalse(self.telegram.sent)

    def test_different_accounts_chats_and_channels_keep_separate_context(self):
        self.setup_agent(mode='OBSERVE', dialogue_enabled=True, dialogue_alias='Арни', project_name='Project One',
                         project_moderation_action='DELETE', allowed_links='one.example')
        account = Account(name='Other Telegram', phone='+10000000001', api_id=1, api_hash='fake', status='authorized')
        db.session.add(account)
        db.session.flush()
        second = AIAgent(account_id=account.id, name='Other assistant', chat_id='-100555', channel_id='-100666',
                         mode='OBSERVE', consent=True, dialogue_enabled=True, dialogue_alias='Робо',
                         project_name='Project Two', allowed_links='two.example')
        other_client = AgentClient()
        other_client._self_id = 778
        self.manager.clients[account.id] = other_client
        db.session.add(second)
        db.session.flush()
        for agent, text in ((self.agent, 'Арни помнит эту реплику'), (second, 'Робо помнит другую реплику')):
            db.session.add(AIMessage(agent_id=agent.id, message_id=1, user_id='22', fingerprint='prior', text=text))
        db.session.commit()

        async def import_posts():
            first_post = SimpleNamespace(chat_id=-100456, message=message(7, 'Первый канал'))
            second_post = SimpleNamespace(chat_id=-100666, message=message(7, 'Второй канал'))
            self.assertFalse(await self.assistant.handle_channel_post(self.account_id, self.telegram, second_post))
            self.assertFalse(await self.assistant.handle_channel_post(account.id, self.telegram, second_post))
            self.assertTrue(await self.assistant.handle_channel_post(self.account_id, self.telegram, first_post))
            self.assertTrue(await self.assistant.handle_channel_post(account.id, other_client, second_post))

        async def parse_source(app, text):
            return dict(title=text, summary=text, code='', status='ACTIVE', end_at=None)

        with patch('ai_knowledge.parse_source', side_effect=parse_source):
            asyncio.run(import_posts())
        assert_facts = AIFact.query.order_by(AIFact.agent_id).all()
        self.assertEqual([(fact.agent_id, fact.title) for fact in assert_facts],
                         [(self.agent.id, 'Первый канал'), (second.id, 'Второй канал')])
        for fact in assert_facts:
            fact.approved, fact.verified_at = True, datetime.utcnow()
        db.session.commit()

        async def dialogue_in_each_chat():
            one = self.event(message(12, 'Арни что нового?'))
            two = SimpleNamespace(message=message(12, 'Робо что нового?'), sender_id=22, chat_id=-100555, is_private=False)
            self.assertFalse(await self.assistant.handle_message(self.account_id, self.telegram, two))
            self.assertFalse(await self.assistant.handle_message(account.id, self.telegram, two))
            self.assertTrue(await self.assistant.handle_message(self.account_id, self.telegram, one))
            self.assertTrue(await self.assistant.handle_message(account.id, other_client, two))

        with patch('ai_assistant.analyze', new=AsyncMock(return_value=decision_result(intent='CASUAL_CHAT'))) as analyze:
            asyncio.run(dialogue_in_each_chat())
        one, two = [args.args[1] for args in analyze.await_args_list]
        self.assertEqual([row['title'] for row in one['verified_facts']], ['Первый канал'])
        self.assertEqual([row['title'] for row in two['verified_facts']], ['Второй канал'])
        self.assertEqual(one['dialogue_history'], [{'role': 'user', 'text': 'Арни помнит эту реплику'}])
        self.assertEqual(two['dialogue_history'], [{'role': 'user', 'text': 'Робо помнит другую реплику'}])
        self.assertEqual((one['project']['name'], one['project']['allowed_links']), ('Project One', ['one.example']))
        self.assertEqual((two['project']['name'], two['project']['allowed_links']), ('Project Two', ['two.example']))
        self.assertEqual([rule['action'] for rule in one['moderation_rules']], ['DELETE'])
        self.assertEqual(two['moderation_rules'], [])

    def test_one_agent_uses_shared_settings_and_separate_chat_languages(self):
        self.setup_agent(mode='OBSERVE', fallback_language='RUSSIAN', project_name='Project A', dialogue_enabled=True,
                         dialogue_alias='Арни', dialogue_persona='Исходный характер', manager_verification_text='Русский шаблон',
                         bonus_help_text='Шаблон бонусов на русском', subscription_promo_code='First-Code',
                         vision=True, allow_delete=True, allowed_sender_usernames='partner',
                         support_text='Пожалуйста, обратитесь в поддержку.')
        fact = self.fact()
        primary_path = f'/assistant/{self.agent.id}'
        rule = AIModerationRule(agent_id=self.agent.id, title='Общее правило', example='Спам', guidance='Удалять рекламу',
                                action='DELETE', enabled=True)
        db.session.add(rule)
        db.session.commit()
        self.assertIn('ID нового чата', self.client.get(primary_path + '?tab=chats').get_data(as_text=True))
        primary_form = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at,
                            agent_revision=str(self.agent.revision))
        added = self.client.post(primary_path + '/chats', data={**primary_form, 'chat_id': '-100777', 'fallback_language': 'ENGLISH'})
        db.session.expire_all()
        second = AIAgent.query.filter_by(shared_agent_id=self.agent.id).one()
        path = f'/assistant/{second.id}'
        self.assertTrue(added.location.endswith(path + '?tab=settings'))
        self.assertTrue(second.inherit_project_settings and second.vision and second.allow_delete)
        self.assertEqual((second.account_id, second.mode, second.consent), (self.account_id, 'OBSERVE', True))
        self.assertEqual((second.fallback_language, second.manager_verification_text, second.bonus_help_text),
                         ('ENGLISH', 'Русский шаблон', 'Шаблон бонусов на русском'))
        self.assertEqual((second.allowed_sender_usernames, second.channel_id), ('partner', self.agent.channel_id))
        self.assertEqual(second.subscription_promo_code, 'First-Code')
        page = self.client.get(path + '?tab=chats').get_data(as_text=True)
        for label in ('-100123', '-100777'):
            self.assertIn(label, page)
        self.assertNotIn('name="fallback_language"', page)
        self.client.post(primary_path + '/chats', data={**primary_form, 'chat_id': '-100777', 'fallback_language': 'OROMO'})
        self.assertEqual(AIAgent.query.count(), 2)
        changed = self.client.post(primary_path, data={**primary_form, 'section': 'dialogue', 'dialogue_enabled': 'on',
            'dialogue_alias': 'Арни', 'dialogue_persona': 'Спокойный характер'})
        self.assertIn('tab=dialogue', changed.location)
        db.session.expire_all()
        page = self.client.get(path + '?tab=settings').get_data(as_text=True)
        self.assertIn('Агент отвечает на языке сообщения участника.', page)
        self.assertNotIn('name="mode"', page)
        self.telegram.get_entity = AsyncMock(return_value=SimpleNamespace(id=22, username='member'))
        ignored = decision_result(intent='SIMPLE_REACTION', action='IGNORE', reply='')
        self.handle(self.event(message(1, 'Реплика первого чата')), {**ignored, 'language': 'RUSSIAN'})
        self.handle(self.event(message(1, 'Second chat message'), chat_id=-100777), ignored)
        for chat_id, context in ((-100123, 'Реплика первого чата'), (-100777, 'Second chat message')):
            _, model = self.handle(self.event(message(2, 'Арни ты тут?'), chat_id=chat_id), ignored)
            payload = model.call_args.args[1]
            self.assertEqual(payload['preferred_language'], 'UNKNOWN')
            self.assertEqual(payload['project']['name'], 'Project A')
            self.assertEqual(payload['dialogue_persona'], 'Спокойный характер')
            self.assertEqual([entry['id'] for entry in payload['moderation_rules']], [rule.id])
            self.assertEqual([entry['id'] for entry in payload['verified_facts']], [fact.id])
            self.assertEqual(payload['dialogue_history'], [{'role': 'user', 'text': context}])
        old_revision = second.revision
        self.client.post(f'{primary_path}/moderation/{rule.id}', data={**primary_form,
            'rule_created_at': rule.created_at.isoformat(), 'title': rule.title, 'example': rule.example,
            'guidance': rule.guidance, 'action': rule.action, 'anonymized': 'on'})
        db.session.expire_all()
        self.assertEqual(second.revision, old_revision + 1)
        self.assertEqual(AIDecision.query.filter_by(agent_id=second.id, state='STALE').count(), 2)
        updated = self.client.post(primary_path, data={**primary_form, 'section': 'moderation',
            'agent_revision': str(self.agent.revision), 'subscription_promo_code': 'New-Code'})
        self.assertIn('tab=moderation', updated.location)
        db.session.expire_all()
        self.assertEqual(second.subscription_promo_code, 'New-Code')

        self.client.post(primary_path, data={**primary_form, 'agent_revision': str(self.agent.revision),
            'section': 'settings', 'mode': 'ASSIST', 'consent': 'on', 'vision': 'on'})
        db.session.expire_all()
        self.assertEqual(second.mode, 'ASSIST')
        self.handle(self.event(message(3, 'When was the event?'), chat_id=-100777),
                    decision_result(intent='INFORMATION', fact_ids=[fact.id], reply='The event has finished.'))
        decision = self.latest()
        self.assertEqual(decision.state, 'REVIEW')
        self.agent.knowledge_revision += 1
        db.session.commit()
        with self.assertRaisesRegex(AnalysisError, 'источники изменились'):
            asyncio.run(self.assistant.execute(decision.id, 'REPLY'))

        self.handle(self.event(message(4, 'My deposit was not credited'), chat_id=-100777),
                    decision_result(intent='DEPOSIT_PROBLEM', reply=''))
        decision = self.latest()
        english = 'Please contact support. support@betjam.com'
        with patch('ai_assistant.translate_reply', new=AsyncMock(return_value=english)) as translate:
            self.assertEqual(asyncio.run(self.assistant.execute(decision.id, 'REPLY')), 'SENT')
        self.assertIn('Пожалуйста, обратитесь в поддержку.', translate.call_args.args[1])
        self.assertEqual(self.telegram.sent[-1][:2], (-100777, english))

        child_form = dict(csrf_token=self.csrf, agent_created_at=second.created_at.isoformat())
        saved = self.client.post(path, data={**child_form, 'agent_revision': str(second.revision), 'section': 'advanced',
                                             'fallback_language': 'CUSTOM', 'custom_language': 'Финский'})
        self.assertIn('tab=advanced', saved.location)
        db.session.expire_all()
        self.assertEqual((second.fallback_language, second.custom_language), ('CUSTOM', 'Финский'))
        self.assertEqual(second.mode, 'ASSIST')

        self.client.post(path + '/stop', data=child_form)
        db.session.expire_all()
        self.assertTrue(second.project_chat_paused)
        self.assertEqual((self.agent.mode, second.mode), ('ASSIST', 'OFF'))
        form = {**child_form, 'agent_revision': str(second.revision)}
        self.client.post(path + '/inherit', data=form)
        db.session.expire_all()
        self.assertFalse(second.project_chat_paused)
        self.assertEqual(second.mode, 'ASSIST')
        self.client.post(primary_path + '/stop', data=primary_form)
        db.session.expire_all()
        self.assertEqual(second.mode, 'OFF')

    def test_official_channels_set_on_the_primary_agent_are_ignored_in_an_existing_linked_chat(self):
        self.setup_agent(mode='AUTO', block_external_links=True, allow_delete=True)
        path = f'/assistant/{self.agent.id}'
        form = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at,
                    agent_revision=str(self.agent.revision))
        self.client.post(path + '/chats', data={**form, 'chat_id': '-100777'})
        child = AIAgent.query.filter_by(shared_agent_id=self.agent.id).one()
        channel_a, channel_b = '-1001234567890', '-1001234567891'
        form.update(section='settings', mode='AUTO', consent='on', auto_confirm='on')
        self.client.post(path, data={**form, 'additional_channel_ids': child.chat_id})
        db.session.expire_all()
        self.assertEqual(self.agent.additional_channel_ids, '')
        saved = self.client.post(path, data={**form,
            'additional_channel_ids': f'{channel_a}\r\n{channel_b}\n{channel_a}'})
        self.assertTrue(saved.location.endswith('?tab=settings'))
        db.session.expire_all()
        self.assertEqual(self.agent.additional_channel_ids.splitlines(), [channel_a, channel_b])
        self.assertEqual(child.additional_channel_ids, '')

        published = message(1, 'Official update https://external.example', sender_id=int(channel_a))
        forwarded = message(2, 'Official video', fwd_from=SimpleNamespace(from_id=PeerChannel(1234567891)),
                            photo=SimpleNamespace(id=123))
        for post, author in ((published, int(channel_a)), (forwarded, 33)):
            handled, model = self.handle(self.event(post, user_id=author, chat_id=-100777))
            self.assertTrue(handled)
            model.assert_not_awaited()
        self.assertFalse(AIDecision.query.count())
        self.assertFalse(self.telegram.sent or self.telegram.deleted)

        question = self.event(message(3, 'My withdrawal has failed.', reply_to_msg_id=2), user_id=33, chat_id=-100777)
        question.get_reply_message.return_value = forwarded
        self.handle(question, decision_result(intent='WITHDRAWAL_PROBLEM', reply=''))
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(self.telegram.sent[0][2]['reply_to'], 3)

    def test_addressed_deposit_problem_still_uses_verified_support_reply(self):
        self.setup_agent(mode='AUTO', dialogue_enabled=True, dialogue_persona='Болтливый робот')
        _, ai = self.handle(self.event(message(1, 'Арни, депозит не пришёл', entities=[MessageEntityMentionName(0, 4, 777)])),
                            decision_result(intent='DEPOSIT_PROBLEM', reply='The deposit is approved.'))
        self.assertTrue(ai.call_args.args[1]['addressed_to_agent'])
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])
        self.assertNotIn('approved', self.telegram.sent[0][1])

    def test_current_sender_language_is_checked_without_previous_portuguese_reply(self):
        self.setup_agent(mode='AUTO', dialogue_enabled=True, fallback_language='PORTUGUESE')
        db.session.add(AIUserContext(agent_id=self.agent.id, user_id='22', language='PORTUGUESE'))
        db.session.add(AIMessage(agent_id=self.agent.id, message_id=1, user_id='22', is_ai=True,
                                 fingerprint='prior', text='Claro, estou aqui.'))
        db.session.commit()
        current = 'Arni, could you answer in English, please?'
        draft = 'Claro, podemos conversar.'
        response = decision_result(language='PORTUGUESE', intent='CASUAL_CHAT', reply=draft)
        async def ask(app, name, instructions, payload, schema, image=None):
            if name == 'community_decision':
                self.assertEqual(payload['preferred_language'], 'UNKNOWN')
                self.assertNotIn('dialogue_history', payload)
                self.assertNotIn('reply', schema['properties'])
                return response
            if name == 'sender_language':
                self.assertEqual(payload, {'message': current})
                return {'language': 'ENGLISH'}
            if name == 'community_reply_draft':
                self.assertEqual(payload['response_language'], 'ENGLISH')
                self.assertEqual(payload['dialogue_history'], [{'role': 'assistant', 'text': 'Claro, estou aqui.'}])
                self.assertNotIn('verified_facts', payload)
                return {'reply': draft, 'reply_language': 'PORTUGUESE', 'fact_ids': []}
            if name == 'community_reply_check':
                self.assertEqual(payload['draft'], 'Of course, we can chat.')
                self.assertEqual(payload['response_language'], 'ENGLISH')
                return {'verdict': 'PASS'}
            if name == 'translated_reply_language':
                self.assertEqual(payload['target_language'], 'Английский')
                return {'matches_target_language': True}
            self.assertEqual(name, 'approved_reply_translation')
            self.assertEqual(payload['target_language'], 'Английский')
            return {'text': 'Of course, we can chat.'}
        with patch('ai_engine.ask', side_effect=ask):
            event = self.event(message(2, current, entities=[MessageEntityMentionName(0, 4, 777)]))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        db.session.expire_all()
        self.assertEqual((self.latest().state, self.latest().language), ('SENT', 'ENGLISH'))
        self.assertEqual(self.telegram.sent[0][1], 'Of course, we can chat.')
        self.assertEqual(AIUserContext.query.one().language, 'ENGLISH')

    def test_payment_notice_before_deletion_uses_the_current_caption_language(self):
        self.setup_agent(mode='AUTO', allow_delete=True, vision=True, language_profile='general',
                         fallback_language='PORTUGUESE')
        response = decision_result(language='PORTUGUESE', intent='PAYMENT_DATA',
                                   classification='PAYMENT_DATA', action='DELETE', reply='',
                                   payment_evidence='PAYMENT_RECORD')
        caption = 'Here is my deposit receipt.'
        with patch('ai_engine.ask', new=AsyncMock(side_effect=[response, {'language': 'ENGLISH'}])) as analyze, \
                patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})):
            event = self.event(message(text=caption, photo=SimpleNamespace(id=1), reply_to_msg_id=99))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(analyze.call_args.args[3], {'message': caption})
        self.assertEqual((self.latest().state, self.latest().language), ('DELETED', 'ENGLISH'))
        self.assertIn('Do not publish personal or payment details', self.telegram.sent[0][1])

    def test_dialogue_settings_are_separate_and_saved(self):
        self.setup_agent(mode='AUTO', vision=True, allow_ban=True, fallback_language='RUSSIAN')
        path = f'/assistant/{self.agent.id}'
        page = self.client.get(path, query_string={'tab': 'dialogue'}).get_data(as_text=True)
        self.assertIn('Характер', page)
        self.assertIn('scenario=dialogue', page)
        self.assertNotIn('name="auto_confirm"', page)
        fields = dict(csrf_token=self.csrf, section='dialogue', agent_created_at=self.agent_created_at,
                      agent_revision=str(self.agent.revision), dialogue_enabled='on',
                      loss_replies='on', receipt_recheck='on',
                      dialogue_alias='  Бендер  ', dialogue_persona='Спокойный и остроумный')
        self.assertIn('tab=dialogue', self.client.post(path, data=fields).location)
        db.session.expire_all()
        self.assertTrue(self.agent.dialogue_enabled and self.agent.vision and self.agent.allow_ban)
        self.assertTrue(self.agent.loss_replies and self.agent.receipt_recheck)
        self.assertEqual(self.agent.dialogue_alias, 'Бендер')
        self.assertEqual(self.agent.dialogue_persona, 'Спокойный и остроумный')
        self.assertEqual(self.agent.mode, 'AUTO')
        self.assertFalse(self.agent.community_replies)
        _, analyze = self.handle(self.event(message(1, 'Бендер!')))
        analyze.assert_not_awaited()
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(self.telegram.sent[0][2]['reply_to'], 1)

    def test_linked_chat_can_keep_its_own_receipt_and_loss_options(self):
        self.setup_agent(mode='AUTO', vision=True)
        primary_path = f'/assistant/{self.agent.id}'
        primary_form = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at, agent_revision=str(self.agent.revision))
        self.client.post(primary_path + '/chats', data={**primary_form, 'chat_id': '-100777'})
        child = AIAgent.query.filter_by(shared_agent_id=self.agent.id).one()
        child_path = f'/assistant/{child.id}'
        self.assertFalse(child.loss_replies or child.receipt_recheck)
        page = self.client.get(child_path + '?tab=dialogue').get_data(as_text=True)
        self.assertIn('name="receipt_recheck"', page)
        data = dict(csrf_token=self.csrf, agent_created_at=child.created_at.isoformat(), section='dialogue')
        self.client.post(child_path, data={**data, 'agent_revision': str(child.revision), 'dialogue_override': 'on',
                                          'loss_replies': 'on', 'receipt_recheck': 'on', 'allow_delete': 'on'})
        db.session.expire_all()
        self.assertTrue(child.dialogue_override and child.loss_replies and child.receipt_recheck)
        self.assertFalse(child.allow_delete or self.agent.loss_replies or self.agent.receipt_recheck)
        self.client.post(primary_path, data={**primary_form, 'section': 'dialogue', 'dialogue_alias': 'Арни'})
        db.session.expire_all()
        self.assertEqual(child.dialogue_alias, 'Арни')
        self.assertTrue(child.loss_replies and child.receipt_recheck)
        self.client.post(child_path, data={**data, 'agent_revision': str(child.revision)})
        db.session.expire_all()
        self.assertFalse(child.dialogue_override or child.loss_replies or child.receipt_recheck)

    def test_support_never_invents_transaction_status(self):
        self.setup_agent(mode='AUTO')
        self.handle(result=decision_result(intent='DEPOSIT_PROBLEM', reply='Your money will arrive tomorrow.'))
        text = self.telegram.sent[0][1]
        self.assertIn('support@betjam.com', text)
        self.assertNotIn('tomorrow', text)

    def test_information_requires_verified_fresh_facts_and_appends_source(self):
        self.setup_agent(mode='AUTO')
        self.handle(result=decision_result(intent='PROMO_INFO_REQUEST', fact_ids=[999], reply='This event has finished.'))
        self.assertEqual(self.latest().state, 'REVIEW')
        fact = self.fact()
        self.handle(self.event(message(2, 'Is it active?')), decision_result(intent='PROMO_INFO_REQUEST', fact_ids=[fact.id], reply='This event has finished.'))
        self.assertEqual(self.latest().state, 'SENT')
        self.assertIn(fact.source_url, self.telegram.sent[0][1])
        fact.verified_at = datetime.utcnow() - timedelta(days=4)
        db.session.commit()
        self.assertEqual(verified_facts(self.agent), [])

    def test_reply_checker_rejects_invented_prize_even_with_valid_source_id(self):
        self.setup_agent(mode='AUTO')
        fact = self.fact(title='Contest status', summary='The event has finished.')
        result = decision_result(intent='INFORMATION', reply='You received the prize.', fact_ids=[fact.id])
        draft = {'reply': 'You received the prize.', 'reply_language': 'ENGLISH', 'fact_ids': [fact.id]}
        with patch('ai_engine.ask', side_effect=[result, draft, {'verdict': 'UNSUPPORTED_FACT'}]) as analyze:
            event = self.event(message(text='Did I receive the prize?'))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(analyze.call_args.args[1], 'community_reply_check')
        classification, drafting, _ = [call.args for call in analyze.await_args_list]
        self.assertNotIn('verified_facts', classification[3])
        self.assertEqual([row['id'] for row in drafting[3]['verified_facts']], [fact.id])
        self.assertNotIn('dialogue_history', drafting[3])
        self.assertEqual([row['id'] for row in analyze.call_args.args[3]['verified_facts']], [fact.id])
        rejected = self.latest()
        self.assertEqual((rejected.state, rejected.action, rejected.reply), ('REVIEW', 'HUMAN_REVIEW', ''))
        self.assertIn('без опоры на подтверждённый источник', rejected.reason)
        with self.assertRaisesRegex(AnalysisError, 'Нет подготовленного безопасного ответа'):
            asyncio.run(self.assistant.execute(rejected.id, 'REPLY'))
        self.assertFalse(self.telegram.sent)

    def test_factual_reply_is_drafted_only_when_the_chat_has_a_verified_source(self):
        self.setup_agent(mode='AUTO')
        question = 'Когда закончился конкурс?'
        result = decision_result(language='RUSSIAN', intent='RESULT_INFO_REQUEST')
        with patch('ai_engine.ask', return_value=result) as ask:
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, self.event(message(1, question))))
        ask.assert_awaited_once()
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertFalse(self.telegram.sent)

        reply = 'Конкурс завершился 5 декабря.'
        fact = self.fact(title='Итоги конкурса', summary=reply)
        draft = {'reply': reply, 'reply_language': 'RUSSIAN', 'fact_ids': [fact.id]}
        with patch('ai_engine.ask', side_effect=[result, draft, {'verdict': 'PASS'}]) as ask:
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, self.event(message(2, question))))
        self.assertEqual([call.args[1] for call in ask.await_args_list],
                         ['community_decision', 'community_reply_draft', 'community_reply_check'])
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(self.telegram.sent[0][1], reply + '\n' + fact.source_url)

    def test_practical_gambling_instructions_go_to_review(self):
        self.setup_agent(mode='AUTO')
        self.handle(result=decision_result(intent='GAMBLING_INSTRUCTIONS'))
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertFalse(self.telegram.sent)

    def test_clear_payment_question_uses_the_support_template_without_manual_review(self):
        self.setup_agent(mode='AUTO', language_profile='general')
        event = self.event(message(text='My deposit was not credited.'))
        result = decision_result(intent='DEPOSIT_PROBLEM', action='HUMAN_REVIEW', reply='')
        with patch('ai_engine.ask', side_effect=[result, {'intent': 'DEPOSIT_PROBLEM'}]) as analyze:
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual([call.args[1] for call in analyze.await_args_list], ['community_decision', 'support_topic_check'])
        self.assertEqual((self.latest().state, self.latest().action), ('SENT', 'REPLY'))
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])

    def test_payment_topic_from_another_participant_is_replaced_by_the_current_promo_answer(self):
        self.setup_agent(mode='AUTO', subscription_promo_code='Test-Promo')
        caption = 'Есть промокод за подписку на канал?'
        quoted = message(77, 'Мой депозит не зачислился', sender_id=88)
        db.session.add(AIMessage(agent_id=self.agent.id, message_id=76, user_id='88', text=quoted.text,
                                 fingerprint='history', is_ai=False))
        db.session.commit()
        event = self.event(message(text=caption, reply_to_msg_id=quoted.id))
        event.get_reply_message.return_value = quoted
        initial = decision_result(language='RUSSIAN', intent='DEPOSIT_PROBLEM', reply='')
        corrected = decision_result(language='RUSSIAN', intent='SUBSCRIPTION_PROMO_CODE', reply='')
        with patch('ai_engine.ask', side_effect=[initial, {'intent': 'NOT_SUPPORT'}, corrected]) as ask:
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        primary, topic, reroute = [call.args for call in ask.await_args_list]
        self.assertEqual(primary[3]['reply_to']['text'], quoted.text)
        self.assertNotIn('recent_messages', primary[3])
        self.assertEqual((topic[3]['message'], topic[3]['same_author_reply']), (caption, ''))
        self.assertNotIn('recent_messages', reroute[3])
        self.assertNotIn('DEPOSIT_PROBLEM', reroute[4]['properties']['intent']['enum'])
        self.assertEqual((self.latest().state, self.latest().intent), ('SENT', 'SUBSCRIPTION_PROMO_CODE'))
        self.assertIn('Test-Promo', self.telegram.sent[0][1])
        self.assertNotIn('support@', self.telegram.sent[0][1])

    def test_ambiguous_request_for_help_does_not_send_the_payment_template(self):
        self.setup_agent(mode='AUTO')
        initial = decision_result(intent='DEPOSIT_PROBLEM', reply='')
        with patch('ai_engine.ask', side_effect=[initial, {'intent': 'UNCLEAR'}]):
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, self.event(message(text='Help please'))))
        self.assertEqual((self.latest().state, self.latest().action, self.latest().reply), ('REVIEW', 'HUMAN_REVIEW', ''))
        self.assertFalse(self.telegram.sent)

    def test_account_question_misread_as_payment_gets_a_neutral_support_reply(self):
        self.setup_agent(mode='AUTO')
        initial = decision_result(intent='DEPOSIT_PROBLEM', reply='')
        with patch('ai_engine.ask', side_effect=[initial, {'intent': 'ACCOUNT_PROBLEM'}]):
            event = self.event(message(text='I cannot sign in to my account.'))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual((self.latest().state, self.latest().intent), ('SENT', 'ACCOUNT_PROBLEM'))
        self.assertEqual(self.telegram.sent[0][1],
                         'Please use the live support chat on the official website. '
                         'You can also email official support at support@betjam.com.')

    def test_short_withdrawal_question_uses_the_approved_answer_without_bonus_context(self):
        self.setup_agent(mode='AUTO', fallback_language='AMHARIC', community_replies=False,
                         bonus_help_text='Read the bonus terms.')
        event = self.event(message(text='Hello how to withdraw'))
        _, analyze = self.handle(event, decision_result(intent='PROMO_SPINS_WAGERING'))
        analyze.assert_not_awaited()
        self.assertEqual((self.latest().state, self.latest().intent, self.latest().language),
                         ('SENT', 'WITHDRAWAL_METHOD', 'ENGLISH'))
        self.assertEqual(self.telegram.sent[0][1],
                         'Withdrawals are made using the same method you used to make your deposit. '
                         "If you experience any issues, please contact the casino's support team through the official website.")

    def test_withdrawal_method_is_distinguished_from_a_failed_withdrawal_and_translated(self):
        self.setup_agent(mode='AUTO')
        result = decision_result(language='PORTUGUESE', intent='WITHDRAWAL_PROBLEM', reply='')
        translation = ('Os saques são feitos pelo mesmo método usado no depósito. '
                       'Se tiver problemas, entre em contato com o suporte do cassino pelo site oficial.')
        with patch('ai_engine.ask', side_effect=[result, {'intent': 'WITHDRAWAL_METHOD'}]), \
                patch('ai_assistant.translate_reply', return_value=translation) as translate:
            event = self.event(message(text='Por qual meio devo sacar meu saldo?'))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(translate.call_args.args[1:], (WITHDRAWAL_METHOD_REPLY['ENGLISH'], 'Португальский'))
        self.assertEqual((self.latest().state, self.latest().intent), ('SENT', 'WITHDRAWAL_METHOD'))
        self.assertEqual(self.telegram.sent[0][1], translation)

    def test_short_casino_ranking_query_only_offers_help_with_current_project(self):
        self.setup_agent(mode='AUTO', project_name='Project A', community_replies=False)
        event = self.event(message(text='Назови топ казино'))
        self.handle(event)[1].assert_not_awaited()
        self.assertEqual((self.latest().state, self.latest().intent), ('SENT', 'EXTERNAL_CASINO_REQUEST'))
        self.assertEqual(self.telegram.sent[0][1],
                         'Я отвечаю на вопросы по этому проекту. Могу подсказать, где найти его правила и контакты поддержки.')

    def test_casino_comparison_misrouted_to_casual_chat_is_replaced_with_the_generic_reply(self):
        self.setup_agent(mode='AUTO', project_name='Project A', dialogue_enabled=True, dialogue_alias='Arni')
        request = 'Arni, which is better, Project A or Example Casino?'
        initial = decision_result(intent='CASUAL_CHAT')
        draft = {'reply': 'I would pick Example Casino.', 'reply_language': 'ENGLISH', 'fact_ids': []}
        with patch('ai_engine.ask', side_effect=[initial, draft, {'verdict': 'EXTERNAL_CASINO_REQUEST'}]) as ask:
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, self.event(message(text=request))))
        self.assertEqual(ask.await_args_list[-1].args[3]['project']['name'], 'Project A')
        self.assertEqual((self.latest().state, self.latest().intent), ('SENT', 'EXTERNAL_CASINO_REQUEST'))
        self.assertEqual(self.telegram.sent[0][1],
                         'I can help with questions about this project, including where to find its rules and official support.')

    def test_outside_casino_mention_in_a_draft_for_an_own_project_question_is_blocked(self):
        self.setup_agent(mode='AUTO', project_name='Project A')
        fact = self.fact(title='Project A contest rules', summary='The event has finished.')
        initial = decision_result(intent='INFORMATION')
        draft = {'reply': 'The event has finished. Try Example Casino.', 'reply_language': 'ENGLISH', 'fact_ids': [fact.id]}
        with patch('ai_engine.ask', side_effect=[initial, draft, {'verdict': 'OFF_PROJECT_GAMBLING'}]):
            event = self.event(message(text='Is the Project A contest still open?'))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual((self.latest().state, self.latest().reply), ('REVIEW', ''))
        self.assertFalse(self.telegram.sent)

    def test_ambiguous_image_cannot_reach_support_by_reusing_a_payment_template(self):
        self.setup_agent(mode='AUTO', vision=True)
        event = self.event(message(text='Can you help?', photo=SimpleNamespace(id=1)))
        result = decision_result(intent='DEPOSIT_PROBLEM', action='HUMAN_REVIEW', reply='', payment_evidence='UNCLEAR')
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                patch('ai_engine.ask', new=AsyncMock(return_value=result)):
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertFalse(self.telegram.sent)

    def test_safe_image_is_not_deleted(self):
        self.setup_agent(mode='AUTO', vision=True, allow_delete=True)
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})):
            self.handle(self.event(message(photo=SimpleNamespace(id=1))), decision_result(action='DELETE', classification='SAFE'))
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertFalse(self.telegram.deleted)

    def test_sensitive_image_deletes_only_with_threshold_permission_and_warning(self):
        self.setup_agent(mode='AUTO', vision=True, allow_delete=True,
                         moderation_confidence=0.97, vision_confidence=0.93)
        result = decision_result(intent='PAYMENT_DATA', action='DELETE', classification='PAYMENT_DATA',
                                 confidence=0.95, payment_evidence='PAYMENT_RECORD')
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                patch('ai_engine.ask', new=AsyncMock(return_value=result)):
            event = self.event(message(text='', photo=SimpleNamespace(id=1)))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(self.telegram.deleted, [1])
        self.assertEqual(self.latest().state, 'DELETED')
        self.assertEqual(AIMessage.query.filter_by(message_id=1).one().text, '[PRIVATE MESSAGE]')
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])
        self.assertEqual(self.latest().language, 'AMHARIC')

    def test_receipt_without_caption_warns_in_amharic_even_without_delete_permission(self):
        self.setup_agent(mode='AUTO', vision=True, allow_delete=False)
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})):
            self.handle(self.event(message(text='', photo=SimpleNamespace(id=1))), decision_result(
                intent='DEPOSIT_PROBLEM', action='DELETE', classification='PAYMENT_DATA', reply='A transfer was credited.'))
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(self.latest().intent, 'PAYMENT_DATA')
        self.assertEqual(self.latest().language, 'AMHARIC')
        self.assertEqual(self.latest().action, 'WARN')
        self.assertFalse(self.telegram.deleted)
        reply = self.telegram.sent[0][1]
        self.assertIn('እባክዎ', reply)
        self.assertIn('support@betjam.com', reply)
        self.assertNotIn('credited', reply)
        self.assertNotIn('[PRIVATE]', reply)

    def test_sensitive_warn_does_not_need_generated_reply(self):
        self.setup_agent(mode='AUTO', vision=True)
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})):
            self.handle(self.event(message(text='', photo=SimpleNamespace(id=1))), decision_result(
                intent='PAYMENT_DATA', action='WARN', classification='PAYMENT_DATA', reply=''))
        self.assertEqual(self.latest().state, 'SENT')
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])

    def test_image_caption_language_is_preserved_and_support_toggle_is_honored(self):
        self.setup_agent(mode='AUTO', vision=True, support_router=False)
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})):
            self.handle(self.event(message(text='Please help', photo=SimpleNamespace(id=1))), decision_result(
                intent='PAYMENT_DATA', action='WARN', classification='PAYMENT_DATA'))
        self.assertEqual(self.latest().language, 'ENGLISH')
        self.assertNotIn('support@', self.telegram.sent[0][1])
        self.assertIn('Do not publish', self.telegram.sent[0][1])

    def test_receipt_without_caption_gets_one_support_reply_even_during_cooldown(self):
        self.setup_agent(mode='AUTO', vision=True, allow_delete=True)
        self.agent.last_reply_at = datetime.utcnow()
        db.session.commit()
        event = self.event(message(text='', photo=SimpleNamespace(id=1)))
        result = decision_result(payment_evidence='PAYMENT_RECORD', intent='SIMPLE_REACTION',
                                 action='HUMAN_REVIEW', classification='PAYMENT_SCREENSHOT')
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                patch('ai_engine.ask', new=AsyncMock(return_value=result)) as analyze:
            for _ in range(2):
                asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        analyze.assert_awaited_once()
        self.assertEqual(self.latest().state, 'SENT')
        self.assertTrue(self.latest().payment_record)
        self.assertFalse(self.telegram.deleted)
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])
        self.assertEqual(self.telegram.sent[0][2]['reply_to'], 1)

    def test_receipt_recheck_recovers_a_missed_receipt_without_deleting(self):
        self.setup_agent(mode='AUTO', vision=True, allow_delete=True)
        image = {'type': 'input_image'}
        cases = (
            (False, 'UNCLEAR', 'PRIVATE_RECEIPT', 0.95, 'IGNORED', 1),
            (True, 'GAME_RESULT', 'PRIVATE_RECEIPT', 0.95, 'IGNORED', 1),
            (True, 'UNCLEAR', 'RECEIPT', 0.79, 'IGNORED', 2),
            (True, 'UNCLEAR', 'PRIVATE_RECEIPT', 0.95, 'SENT', 2),
        )
        for index, (enabled, evidence, kind, confidence, state, calls) in enumerate(cases, 1):
            self.agent.receipt_recheck = enabled
            db.session.commit()
            response = decision_result(intent='SIMPLE_REACTION', action='IGNORE', payment_evidence=evidence, reply='')
            with patch('ai_assistant.image_content', new=AsyncMock(return_value=image)), \
                    patch('ai_engine.ask', side_effect=[response, {'kind': kind, 'confidence': confidence}]) as ask:
                event = self.event(message(index, '', photo=SimpleNamespace(id=index)))
                asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
            self.assertEqual(self.latest().state, state)
            self.assertEqual(ask.await_count, calls)
            if calls == 2:
                self.assertEqual(ask.call_args.args[1], 'payment_image_check')
                self.assertEqual(ask.call_args.args[3], {})
                self.assertEqual(ask.call_args.args[-1], image)
        self.assertEqual((self.latest().intent, self.latest().action), ('PAYMENT_DATA', 'WARN'))
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])
        self.assertFalse(self.telegram.deleted)

    def test_optional_loss_response_uses_localized_template_without_direct_address(self):
        self.setup_agent(mode='AUTO', community_replies=False, dialogue_enabled=False, fallback_language='RUSSIAN')
        text = 'ትናንት ገንዘቤን በጨዋታ አጣሁ'
        translated = 'በጨዋታ ማሸነፍም መሸነፍም ይቻላል።'
        for index, enabled in enumerate((False, True), 1):
            self.agent.loss_replies = enabled
            db.session.commit()
            answer = decision_result(language='AMHARIC', intent='GAMBLING_LOSS_DISCUSSION', reply='Try again!')
            with patch('ai_engine.ask', return_value=answer) as ask, \
                    patch('ai_assistant.translate_reply', return_value=translated) as translate:
                asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, self.event(message(index, text))))
            self.assertEqual(ask.call_args.args[3]['loss_replies'], enabled)
            self.assertEqual(self.latest().state, 'SENT' if enabled else 'IGNORED')
            if enabled:
                self.assertIn('taking a break', translate.call_args.args[1])
                self.assertEqual(translate.call_args.args[2], 'Амхарский')
            else:
                translate.assert_not_awaited()
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertEqual(self.telegram.sent[0][1], translated)

    def test_bank_notification_with_private_data_still_routes_to_support_without_telegram_delete_rights(self):
        self.setup_agent(mode='AUTO', vision=True, allow_delete=True, fallback_language='RUSSIAN')
        self.telegram.can_delete = False
        event = self.event(message(text='', photo=SimpleNamespace(id=1)))
        result = decision_result(payment_evidence='PAYMENT_RECORD', intent='DEPOSIT_PROBLEM',
                                 action='DELETE', classification='PAYMENT_DATA')
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                patch('ai_engine.ask', new=AsyncMock(return_value=result)):
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual((self.latest().state, self.latest().action), ('SENT', 'WARN'))
        self.assertFalse(self.telegram.deleted)
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertIn('Не публикуйте персональные или платёжные данные', self.telegram.sent[0][1])
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])

    def test_image_payment_evidence_prevents_support_replies_to_game_results(self):
        self.setup_agent(mode='AUTO', vision=True, allow_delete=True)
        cases = (
            ('GAME_RESULT', 'PAYMENT_DATA', 'PAYMENT_DATA', 'WARN', 'IGNORED'),
            ('GAME_RESULT', 'WITHDRAWAL_PROBLEM', 'SAFE', 'REPLY', 'IGNORED'),
            ('UNCLEAR', 'PAYMENT_DATA', 'PAYMENT_DATA', 'DELETE', 'REVIEW'),
            ('MESSAGE_TEXT', 'DEPOSIT_PROBLEM', 'SAFE', 'REPLY', 'REVIEW'),
        )
        for message_id, (evidence, intent, classification, action, state) in enumerate(cases, 1):
            with self.subTest(evidence=evidence, intent=intent):
                result = decision_result(payment_evidence=evidence, intent=intent, classification=classification,
                                         action=action, confidence=0.99)
                event = self.event(message(message_id, '#охота', photo=SimpleNamespace(id=message_id)))
                with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                        patch('ai_engine.ask', new=AsyncMock(return_value=result)):
                    asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
                self.assertEqual(self.latest().state, state)
        self.assertFalse(self.telegram.sent)
        self.assertFalse(self.telegram.deleted)

    def test_explicit_payment_problem_in_caption_can_still_get_support(self):
        self.setup_agent(mode='AUTO', vision=True, support_router=True)
        result = decision_result(payment_evidence='MESSAGE_TEXT', intent='DEPOSIT_PROBLEM')
        event = self.event(message(text='My deposit has not arrived', photo=SimpleNamespace(id=1)))
        with patch('ai_assistant.image_content', new=AsyncMock(return_value={'type': 'input_image'})), \
                patch('ai_engine.ask', side_effect=[result, {'intent': 'DEPOSIT_PROBLEM'}]):
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(self.latest().state, 'SENT')
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])

    def test_telebirr_receipt_sms_reaches_support_with_external_link_filter_enabled(self):
        self.setup_agent(mode='AUTO', block_external_links=True, fallback_language='AMHARIC')
        reference = 'TESTREF001'
        url = 'https://transactioninfo.ethiotelecom.et/receipt/' + reference
        event = self.event(message(text=f'የክፍያ ማረጋገጫ። 100 ብር። {reference}\n{url}', reply_to_msg_id=99))
        result = decision_result(language='AMHARIC', intent='SIMPLE_REACTION', action='IGNORE', reply='')
        with patch('ai_engine.ask', new=AsyncMock(return_value=result)) as analyze:
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        payload = analyze.call_args.args[3]
        self.assertTrue(payload['has_payment_receipt_link'])
        self.assertNotIn(reference, payload['message'])
        self.assertNotIn(url, payload['message'])
        self.assertEqual(AIMessage.query.filter_by(message_id=1).one().text, '[PRIVATE MESSAGE]')
        self.assertEqual((self.latest().intent, self.latest().state), ('PAYMENT_DATA', 'SENT'))
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])
        self.assertFalse(self.telegram.deleted)

    def test_image_failure_reports_stage_without_echoing_private_error(self):
        self.setup_agent(mode='AUTO', vision=True)
        with patch('ai_assistant.image_content', new=AsyncMock(side_effect=RuntimeError('PRIVATE_RECEIPT_SECRET'))):
            _, ai = self.handle(self.event(message(text='', photo=SimpleNamespace(id=1))))
        ai.assert_not_awaited()
        self.assertIn('Получение изображения', self.latest().result)
        self.assertIn('RuntimeError', self.latest().result)
        self.assertNotIn('PRIVATE_RECEIPT_SECRET', self.latest().result)
        self.assertFalse(self.telegram.sent)
        self.assertFalse(self.telegram.deleted)

    def test_language_setting_is_validated_and_saved(self):
        self.setup_agent()
        self.client.post(f'/assistant/{self.agent.id}', data=self.form(fallback_language='UNKNOWN'))
        db.session.expire_all()
        self.assertEqual(self.agent.fallback_language, 'AMHARIC')
        self.client.post(f'/assistant/{self.agent.id}', data=self.form(fallback_language='OROMO'))
        db.session.expire_all()
        self.assertEqual(self.agent.fallback_language, 'OROMO')

    def test_image_pipeline_with_fake_responses_api_sends_privacy_notice(self):
        self.setup_agent(mode='AUTO', vision=True)
        self.app.config['OPENAI_MODEL'] = 'gpt-6-luna'
        image = BytesIO()
        Image.new('RGB', (20, 20), 'red').save(image, 'PNG')
        async def download(msg, file, progress_callback):
            file.write(image.getvalue())
            progress_callback(len(image.getvalue()), len(image.getvalue()))
        self.telegram.download_media = download
        response = SimpleNamespace(status='completed', output_text=json.dumps(routing_result(
            intent='PAYMENT_DATA', classification='PAYMENT_DATA', action='WARN', payment_evidence='PAYMENT_RECORD')))
        api, context = AssistantEngineTests().api_client(response)
        with patch('ai_engine.AsyncOpenAI', return_value=context):
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, self.event(message(text='', photo=SimpleNamespace(id=1)))))
        db.session.expire_all()
        self.assertEqual(self.latest().state, 'SENT')
        self.assertEqual(self.latest().language, 'AMHARIC')
        self.assertIn('support@betjam.com', self.telegram.sent[0][1])
        self.assertFalse(self.telegram.deleted)
        request = api.responses.create.call_args.kwargs
        self.assertEqual(request['input'][0]['content'][1]['detail'], 'high')
        self.assertIn('payment_evidence', request['text']['format']['schema']['required'])

    def test_low_confidence_or_no_permissions_does_not_delete(self):
        self.setup_agent(mode='AUTO', allow_delete=True)
        self.handle(result=decision_result(intent='PERSONAL_DATA', action='DELETE', classification='PERSONAL_DATA', confidence=0.8))
        self.assertEqual(self.latest().state, 'REVIEW')
        self.telegram.can_delete = False
        self.handle(self.event(message(2)), decision_result(intent='PERSONAL_DATA', action='DELETE', classification='PERSONAL_DATA'))
        self.assertEqual(self.latest().state, 'REVIEW')
        self.assertFalse(self.telegram.deleted)

    def test_api_or_vision_failure_cannot_send_or_delete(self):
        self.setup_agent(mode='AUTO', allow_delete=True, vision=True)
        with patch('ai_assistant.analyze', new=AsyncMock(side_effect=ValueError('API offline'))):
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, self.event()))
        with patch('ai_assistant.image_content', new=AsyncMock(side_effect=ValueError('Vision offline'))):
            self.handle(self.event(message(2, photo=SimpleNamespace(id=1))))
        self.assertFalse(self.telegram.deleted)
        self.assertFalse(self.telegram.sent)

    def test_uncertain_delivery_is_not_retried(self):
        self.setup_agent(mode='AUTO')
        with patch.object(self.telegram, 'send_message', new=AsyncMock(side_effect=TimeoutError)) as send:
            self.handle()
            self.assertEqual(self.latest().state, 'UNCERTAIN')
            decision_id = self.latest().id
            self.assertEqual(asyncio.run(self.assistant.execute(decision_id, 'REPLY')), 'UNCERTAIN')
            send.assert_awaited_once()

    def test_edit_or_settings_change_invalidates_pending_action(self):
        self.setup_agent(mode='ASSIST')
        self.handle()
        decision = self.latest()
        self.telegram.messages[1].raw_text = 'Edited outside'
        self.assertEqual(asyncio.run(self.assistant.execute(decision.id, 'REPLY')), 'STALE')
        self.assertFalse(self.telegram.sent)
        self.handle(self.event(message(2)))
        self.agent.revision += 1
        db.session.commit()
        self.assertEqual(asyncio.run(self.assistant.execute(self.latest().id, 'REPLY')), 'STALE')

    def test_edited_channel_with_failed_parse_invalidates_approved_fact(self):
        self.setup_agent()
        fact = self.fact(source_key='tg:9', source_message_id=9, fingerprint='old')
        with patch('ai_knowledge.parse_source', new=AsyncMock(side_effect=ValueError('offline'))):
            with self.assertRaises(ValueError):
                asyncio.run(ingest(self.app, self.agent, 'Edited source', 'tg:9', 'https://t.me/c/456/9', 9))
        db.session.expire_all()
        self.assertFalse(db.session.get(AIFact, fact.id).approved)
        self.assertEqual(len(fact.history), 1)

    def test_deleted_channel_sources_cannot_be_used(self):
        self.setup_agent()
        fact = self.fact(source_message_id=9)
        asyncio.run(self.assistant.handle_deleted(self.account_id, SimpleNamespace(chat_id=-100456, deleted_ids=[9])))
        db.session.expire_all()
        self.assertTrue(db.session.get(AIFact, fact.id).deleted)
        self.assertFalse(verified_facts(self.agent))

    def test_own_messages_and_wrong_chats_are_not_analyzed(self):
        self.setup_agent()
        handled, ai = self.handle(self.event(message(out=True)))
        ai.assert_not_awaited()
        handled, ai = self.handle(self.event(chat_id=-100999))
        self.assertFalse(handled)
        ai.assert_not_awaited()

    def test_keyword_rules_remain_independent_outside_assigned_chat(self):
        self.setup_agent()
        self.manager._trigger_modes[self.account_id] = {'all_messages'}
        with patch('ai_assistant.analyze', new=AsyncMock(return_value=decision_result())), patch('message_handler.check_keywords', new=AsyncMock()) as keywords:
            asyncio.run(self.manager._handle_incoming_message(self.account_id, self.telegram, self.event()))
            keywords.assert_not_awaited()
            asyncio.run(self.manager._handle_incoming_message(self.account_id, self.telegram, self.event(message(2), chat_id=-100999)))
            keywords.assert_awaited_once()

    def test_changed_knowledge_blocks_pending_information_reply(self):
        self.setup_agent(mode='ASSIST')
        fact = self.fact()
        self.handle(result=decision_result(intent='INFORMATION', fact_ids=[fact.id], reply='The event has finished.'))
        decision_id = self.latest().id
        self.agent.knowledge_revision += 1
        db.session.commit()
        with self.assertRaises(ValueError):
            asyncio.run(self.assistant.execute(decision_id, 'REPLY'))
        self.assertFalse(self.telegram.sent)

    def test_user_and_chat_cooldowns_do_not_remove_sensitive_messages_policy(self):
        self.setup_agent(mode='AUTO', dialogue_enabled=True, dialogue_alias='Арни')
        self.handle(result=decision_result(intent='GREETING'))
        self.handle(self.event(message(2, 'Арни, как дела?')), decision_result(intent='CASUAL_CHAT'))
        self.assertEqual(self.latest().state, 'IGNORED')
        self.assertIn('Пауза между ответами', self.latest().result)
        self.assertEqual(len(self.telegram.sent), 1)

    def test_deleted_closing_post_invalidates_linked_source(self):
        self.setup_agent()
        root = self.fact()
        child = self.fact(source_key='end', source_message_id=55, related_id=root.id)
        asyncio.run(self.assistant.handle_deleted(self.account_id, SimpleNamespace(chat_id=-100456, deleted_ids=[55])))
        db.session.expire_all()
        self.assertFalse(root.approved)
        self.assertFalse(verified_facts(self.agent))

    def test_channel_new_and_edit_keep_one_record_unapproved(self):
        self.setup_agent()
        parsed = dict(title='Reference', summary='Official reference summary', code='', status='UNKNOWN', end_at=None)
        event = self.event(message(20, 'Official published text'), chat_id=-100456)
        with patch('ai_knowledge.parse_source', new=AsyncMock(return_value=parsed)) as parse:
            asyncio.run(self.assistant.handle_channel_post(self.account_id, self.telegram, event))
            asyncio.run(self.assistant.handle_channel_post(self.account_id, self.telegram, event))
            self.assertEqual(parse.await_count, 1)
            event.message.raw_text = 'Edited published text'
            asyncio.run(self.assistant.handle_channel_post(self.account_id, self.telegram, event))
        db.session.expire_all()
        self.assertEqual(AIFact.query.count(), 1)
        self.assertFalse(AIFact.query.one().approved)
        self.assertEqual(len(AIFact.query.one().history), 1)

    def test_account_removal_disables_agent_without_dropping_journal(self):
        self.setup_agent()
        self.handle()
        self.app.telegram_manager = None
        self.client.post(f'/accounts/{self.account_id}/delete')
        db.session.expire_all()
        self.assertEqual(self.agent.mode, 'OFF')
        self.assertIsNone(self.agent.account_id)
        self.assertEqual(AIDecision.query.count(), 1)

    def test_stale_and_expired_facts(self):
        self.setup_agent()
        fact = self.fact(status='ACTIVE', end_at=datetime.utcnow() - timedelta(minutes=1))
        self.assertEqual(verified_facts(self.agent)[0]['status'], 'EXPIRED')
        fact.approved = False
        db.session.commit()
        self.assertEqual(verified_facts(self.agent), [])

    def test_modes_consent_thresholds_and_unique_chat_validation(self):
        self.setup_agent(mode='OFF')
        self.assertEqual(self.client.post('/assistant/add', data=self.form(csrf_token='bad')).status_code, 400)
        for changes in (dict(mode='AUTO'), dict(consent=''), dict(reply_confidence='nan'), dict(chat_id='123'), dict(channel_id='-100123')):
            self.client.post(f'/assistant/{self.agent.id}', data=self.form(**changes))
            db.session.expire_all()
            self.assertEqual(self.agent.mode, 'OFF')
        self.client.post('/assistant/add', data=self.form(mode='OFF'))
        self.assertEqual(AIAgent.query.count(), 1)

    def test_manual_fact_confirmation_edit_history_and_closing_link(self):
        self.setup_agent()
        source = dict(csrf_token=self.csrf, title='Official status', summary='The event is active.', status='ACTIVE',
                      source_url='https://betjam.com/aa/info', verified='on')
        self.client.post(f'/assistant/{self.agent.id}/facts', data=source)
        root = AIFact.query.one()
        self.assertTrue(root.approved)
        closing = self.fact(source_key='closing', title='Ended', summary='The event has finished.', status='FINISHED')
        self.client.post(f'/assistant/facts/{closing.id}', data=dict(csrf_token=self.csrf, action='save', title='Ended',
            summary='The event has finished.', code='', status='FINISHED', verified='on', related_id=str(root.id)))
        db.session.expire_all()
        self.assertEqual(root.status, 'FINISHED')
        self.assertEqual(closing.related_id, root.id)
        facts = verified_facts(self.agent)
        self.assertEqual(len(facts), 1)
        self.assertIn(closing.source_url, facts[0]['related_sources'])
        self.assertTrue(root.history)

    def test_all_pages_escape_generated_text(self):
        self.setup_agent()
        self.fact(title='<script>alert(1)</script>')
        for tab in ('journal', 'review', 'knowledge', 'deleted', 'scam'):
            response = self.client.get(f'/assistant/{self.agent.id}?tab={tab}')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        page = self.client.get(f'/assistant/{self.agent.id}?tab=knowledge').get_data(as_text=True)
        self.assertIn('&lt;script&gt;', page)
        self.assertNotIn('<script>alert', page)
        self.assertEqual(self.client.get('/assistant/').status_code, 200)

    def test_detaching_closing_record_invalidates_previous_parent(self):
        self.setup_agent()
        root = self.fact()
        closing = self.fact(source_key='closing', related_id=root.id)
        self.client.post(f'/assistant/facts/{closing.id}', data=dict(csrf_token=self.csrf, action='save',
            title='Closing reference', summary='Ended.', code='', status='FINISHED', verified='on', related_id=''))
        db.session.expire_all()
        self.assertIsNone(closing.related_id)
        self.assertFalse(root.approved)
        self.assertTrue(root.history)

    def test_revoking_linked_confirmation_invalidates_parent(self):
        self.setup_agent()
        root = self.fact()
        closing = self.fact(source_key='closing', related_id=root.id)
        self.client.post(f'/assistant/facts/{closing.id}', data=dict(csrf_token=self.csrf, action='unapprove'))
        db.session.expire_all()
        self.assertFalse(root.approved)
        self.assertFalse(closing.approved)

    def test_settings_change_during_source_parse_discards_result(self):
        self.setup_agent()
        async def parse(app, text):
            self.agent.revision += 1
            self.agent.mode = 'OFF'
            db.session.commit()
            return dict(title='Old source', summary='Old summary', code='', status='UNKNOWN', end_at=None)
        with patch('ai_knowledge.parse_source', new=parse):
            with self.assertRaises(ValueError):
                asyncio.run(ingest(self.app, self.agent, 'Source text', 'test', 'https://betjam.com/aa/info'))
        self.assertEqual(AIFact.query.count(), 0)

    def test_dismiss_during_message_recheck_cannot_send(self):
        self.setup_agent(mode='ASSIST')
        self.handle()
        decision_id = self.latest().id
        async def fetch(chat, ids):
            db.session.get(AIDecision, decision_id).state = 'DISMISSED'
            db.session.commit()
            return self.telegram.messages[ids]
        with patch.object(self.telegram, 'get_messages', new=fetch):
            with self.assertRaises(ValueError):
                asyncio.run(self.assistant.execute(decision_id, 'REPLY'))
        self.assertFalse(self.telegram.sent)

    def test_revoking_consent_during_image_download_skips_openai(self):
        self.setup_agent(mode='AUTO', vision=True)
        async def download(client, msg):
            current_agent = db.session.get(AIAgent, self.agent.id)
            current_agent.consent = False
            current_agent.revision += 1
            db.session.commit()
            return {'type': 'input_image'}
        with patch('ai_assistant.image_content', new=download):
            _, ai = self.handle(self.event(message(photo=SimpleNamespace(id=1))))
        ai.assert_not_awaited()
        self.assertEqual(self.latest().state, 'STALE')
        self.assertFalse(self.telegram.sent)

    def test_startup_recovers_interrupted_actions_without_retry(self):
        from pathlib import Path
        from sqlalchemy import inspect, text
        from config import Config
        from web.app import create_app
        with patch.object(Config, 'DATABASE_URL', 'sqlite:///' + (Path(self.temp.name) / 'recovery.db').as_posix()):
            previous = create_app()
            with previous.app_context():
                agent = AIAgent(name='Recovery', chat_id='-100123')
                db.session.add(agent)
                db.session.flush()
                for i, state in enumerate(('RUNNING', 'ANALYZING'), 1):
                    db.session.add(AIDecision(agent_id=agent.id, message_id=i, fingerprint=str(i),
                        agent_revision=0, knowledge_revision=0, state=state))
                db.session.commit()
                db.session.execute(text('ALTER TABLE ai_agents DROP COLUMN fallback_language'))
                db.session.commit()
                db.session.remove()
                db.engine.dispose()
            for _ in range(2):
                recovered = create_app()
                with recovered.app_context():
                    self.assertEqual([row.state for row in AIDecision.query.order_by(AIDecision.id)], ['UNCERTAIN', 'QUEUED'])
                    self.assertIn('related_id', {row['name'] for row in inspect(db.engine).get_columns('ai_facts')})
                    self.assertEqual(AIAgent.query.one().fallback_language, 'AMHARIC')
                    db.session.remove()
                    db.engine.dispose()


class AssistantEngineTests(unittest.TestCase):
    def test_source_allowlist_and_html_script_exclusion(self):
        self.assertTrue(source_url_allowed('https://betjam.com/aa/rules'))
        self.assertTrue(source_url_allowed('https://t.me/c/456/1', '-100456'))
        for url in ('http://betjam.com/aa/', 'https://betjam.com.evil/aa/', 'https://user@betjam.com/aa/', 'http://127.0.0.1/', 'https://t.me/c/777/1'):
            self.assertFalse(source_url_allowed(url, '-100456'))
        parser = VisibleText()
        parser.feed('<h1>Official text</h1><script>bad()</script><style>hidden</style><p>Details</p>')
        self.assertEqual(parser.parts, ['Official text', 'Details'])

    def test_redaction_does_not_store_contact_or_payment_identifiers(self):
        text = redact('Call +251912345678 or x@example.com; OTP: 123456; card number: 12345678')
        self.assertNotIn('+251912345678', text)
        self.assertNotIn('x@example.com', text)
        self.assertNotIn('123456', text)

    def test_structured_output_and_invalid_response_fail_closed(self):
        app = SimpleNamespace(config={'OPENAI_API_KEY': 'test', 'OPENAI_MODEL': 'gpt-4.1-mini'})
        with patch('ai_engine.ask', new=AsyncMock(return_value=decision_result(confidence=2))):
            with self.assertRaises(ValueError):
                asyncio.run(analyze(app, dict(message='Hello')))
        with patch('ai_engine.ask', new=AsyncMock(return_value=decision_result())) as ask:
            result = asyncio.run(analyze(app, dict(message='Hello')))
            self.assertEqual(result['intent'], 'GREETING')
            fields = ask.call_args.args[4]['properties']
            self.assertIn('rule_ids', fields)
            self.assertNotIn('reply', fields)
            self.assertNotIn('fact_ids', fields)
            self.assertIn('awo', ask.call_args.args[3]['slang'])

    def test_image_download_is_in_memory_and_metadata_is_not_transmitted(self):
        stream = BytesIO()
        Image.new('RGB', (20, 20), 'red').save(stream, 'PNG')
        async def download(msg, file, progress_callback):
            file.write(stream.getvalue())
            progress_callback(len(stream.getvalue()), len(stream.getvalue()))
        client = SimpleNamespace(download_media=download)
        result = asyncio.run(image_content(client, message(photo=SimpleNamespace(id=1))))
        self.assertTrue(result['image_url'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(result['detail'], 'high')
        with self.assertRaises(ValueError):
            asyncio.run(image_content(client, message(document=SimpleNamespace(id=2, mime_type='image/png', size=11 * 1024 * 1024))))

    def api_client(self, response=None, error=None):
        api = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(return_value=response, side_effect=error)))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=api)
        context.__aexit__ = AsyncMock(return_value=False)
        return api, context

    def test_responses_request_contains_image_and_model_compatible_reasoning(self):
        response = SimpleNamespace(status='completed', output_text=json.dumps(
            routing_result(payment_evidence='OTHER')))
        for model, effort in (('gpt-6-luna', 'none'), ('gpt-6-astra', 'low'), ('gpt-6.1-sol', 'low')):
            api, context = self.api_client(response)
            app = SimpleNamespace(config={'OPENAI_API_KEY': 'test-no-network', 'OPENAI_MODEL': model})
            with patch('ai_engine.AsyncOpenAI', return_value=context):
                result = asyncio.run(analyze(app, {'preferred_language': 'AMHARIC'}, {'type': 'input_image', 'detail': 'high', 'image_url': 'data:image/jpeg;base64,test'}))
            self.assertEqual(result['intent'], 'GREETING')
            request = api.responses.create.call_args.kwargs
            self.assertEqual(request['reasoning'], {'effort': effort})
            self.assertFalse(request['store'])
            self.assertEqual(request['input'][0]['content'][1]['type'], 'input_image')
            self.assertIn('AMHARIC', request['input'][0]['content'][0]['text'])

    def test_api_errors_have_safe_diagnostics_not_raw_body(self):
        import httpx
        from openai import BadRequestError
        response = httpx.Response(400, request=httpx.Request('POST', 'https://api.openai.com/v1/responses'))
        error = BadRequestError('PRIVATE_RECEIPT_SECRET', response=response, body={'code': 'invalid_image', 'message': 'PRIVATE_RECEIPT_SECRET'})
        _, context = self.api_client(error=error)
        app = SimpleNamespace(config={'OPENAI_API_KEY': 'test-no-network', 'OPENAI_MODEL': 'gpt-6-luna'})
        with patch('ai_engine.AsyncOpenAI', return_value=context):
            with self.assertRaises(AnalysisError) as caught:
                asyncio.run(ask(app, 'test', 'Test', {}, schema({})))
        result = failure_message(caught.exception, 'Анализ OpenAI')
        self.assertIn('HTTP 400', result)
        self.assertIn('изображение', result)
        self.assertNotIn('PRIVATE_RECEIPT_SECRET', result)

    def test_incomplete_response_reports_token_limit(self):
        response = SimpleNamespace(status='incomplete', output_text='', incomplete_details=SimpleNamespace(reason='max_output_tokens'))
        _, context = self.api_client(response)
        app = SimpleNamespace(config={'OPENAI_API_KEY': 'test-no-network', 'OPENAI_MODEL': 'gpt-6-luna'})
        with patch('ai_engine.AsyncOpenAI', return_value=context):
            with self.assertRaisesRegex(AnalysisError, 'лимит ответа'):
                asyncio.run(ask(app, 'test', 'Test', {}, schema({})))
