import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

import test_ai_assistant as helpers
import test_features as fixtures
from ai_engine import fingerprint
from ai_links import has_blocked_link, normalize_allowlist
from ai_moderation import LEGACY_RECRUITMENT_PRESET, moderation_rules, upgrade_recruitment_preset
from models import AIDecision, AIModerationRule, db


class LinkRuleTests(unittest.TestCase):
    setUp = fixtures.FeaturesTest.setUp
    tearDown = fixtures.FeaturesTest.tearDown
    setup_agent = helpers.AssistantTests.setup_agent
    event = helpers.AssistantTests.event
    handle = helpers.AssistantTests.handle
    latest = helpers.AssistantTests.latest

    def test_allowlist_matches_exact_hosts_subdomains_and_specific_channels(self):
        settings = SimpleNamespace(block_external_links=True, allowed_links=normalize_allowlist(
            'trusted.example\n*.trusted.example\nhttps://t.me/OurChannel\nt.me/c/123\n'))
        for url in ('https://trusted.example/info', 'www.trusted.example', 'https://t.me/s/ourchannel/3',
                    'https://telegram.me/OurChannel/12', 't.me/c/123/45'):
            with self.subTest(url=url):
                self.assertFalse(has_blocked_link(settings, helpers.message(text=url)))
        for url in ('https://untrusted.example', 'https://trusted.example.evil.example',
                    'https://trusted.example@evil.example', 'https://t.me/otherchannel',
                    'https://t.me/+invitation', 'https://t.me/c/1234/45', 'tg://join?invite=abc'):
            with self.subTest(url=url):
                self.assertTrue(has_blocked_link(settings, helpers.message(text=url)))
        for invalid in ('t.me', 'https://t.me/+invitation', 'http://trusted.example/?redirect=1', 'bad host'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_allowlist(invalid)

    def test_detects_hidden_text_button_and_visible_entity_destinations(self):
        settings = SimpleNamespace(block_external_links=True, allowed_links='trusted.example')
        hidden = helpers.message(text='Trusted page', entities=[MessageEntityTextUrl(0, 12, 'https://evil.example')])
        button = helpers.message(text='Button', reply_markup=SimpleNamespace(rows=[
            SimpleNamespace(buttons=[SimpleNamespace(url='https://evil.example')]),
        ]))
        visible = helpers.message(text='evil.example', get_entities_text=lambda entity: [
            (MessageEntityUrl(0, 12), 'evil.example'),
        ])
        self.assertTrue(all(has_blocked_link(settings, message) for message in (hidden, button, visible)))
        before = fingerprint(hidden)
        hidden.entities[0].url = 'https://trusted.example'
        self.assertNotEqual(fingerprint(hidden), before)
        self.assertFalse(has_blocked_link(settings, hidden))

    def test_receipt_link_exception_only_covers_the_provider_receipt_path(self):
        settings = SimpleNamespace(block_external_links=True, allowed_links='')
        receipt = 'https://transactioninfo.ethiotelecom.et/receipt/TESTREF001'
        self.assertFalse(has_blocked_link(settings, helpers.message(text=receipt)))
        for invalid in (
                receipt + '?redirect=1', receipt.replace('https://', 'http://'),
                receipt.replace('.et/receipt', '.et.evil.example/receipt'),
                receipt.replace('/receipt/', '/somewhere/'), receipt + ' https://evil.example'):
            with self.subTest(url=invalid):
                self.assertTrue(has_blocked_link(settings, helpers.message(text=invalid)))

    def test_external_url_deletes_without_openai_or_image_analysis(self):
        self.setup_agent(mode='AUTO', allow_delete=True, block_external_links=True, vision=False)
        event = self.event(helpers.message(text='https://evil.example', photo=SimpleNamespace(id=14)))
        handled, analyze = self.handle(event)
        self.assertTrue(handled)
        analyze.assert_not_awaited()
        self.assertEqual(self.telegram.deleted, [1])
        self.assertEqual(self.latest().state, 'DELETED')
        self.assertTrue(self.latest().blocked_link)
        self.assertEqual(self.latest().model, 'Фильтр ссылок')
        self.assertEqual(self.telegram.sent, [])

    def test_observe_assist_and_missing_delete_permission_do_not_delete(self):
        self.setup_agent(mode='OBSERVE', allow_delete=True, block_external_links=True)
        for index, (mode, allow_delete, state) in enumerate([
            ('OBSERVE', True, 'OBSERVED'), ('ASSIST', True, 'REVIEW'), ('AUTO', False, 'REVIEW'),
        ], 1):
            self.agent.mode, self.agent.allow_delete = mode, allow_delete
            db.session.commit()
            _, analyze = self.handle(self.event(helpers.message(index, 'https://evil.example')))
            analyze.assert_not_awaited()
            self.assertEqual(self.latest().state, state)
        self.assertEqual(self.telegram.deleted, [])

    def test_link_filter_protects_telegram_staff_and_ignores_a_fake_title(self):
        self.setup_agent(mode='AUTO', allow_delete=True, block_external_links=True)
        roles = {
            21: SimpleNamespace(is_admin=True, is_creator=True),
            22: SimpleNamespace(is_admin=True, is_creator=False, change_info=True, delete_messages=True),
            23: SimpleNamespace(is_admin=True, is_creator=False, ban_users=True),
            24: SimpleNamespace(is_admin=False, is_creator=False),
            'me': SimpleNamespace(delete_messages=True),
        }
        cases = ((21, 'OWNER'), (22, 'ADMIN'), (23, 'MODERATOR'), (-100123, 'ANONYMOUS_ADMIN'), (24, 'MEMBER'))
        with patch.object(self.telegram, 'get_permissions', new=AsyncMock(side_effect=lambda chat, user: roles[user])):
            for message_id, (user, role) in enumerate(cases, 1):
                self.handle(self.event(helpers.message(message_id, 'https://external.example', post_author='Admin'), user_id=user))
                row = self.latest()
                self.assertEqual(row.sender_role, role)
                self.assertEqual(row.state, 'DELETED' if role == 'MEMBER' else 'REVIEW')
                if role == 'MODERATOR':
                    page = self.client.get(f'/assistant/{self.agent.id}?case={row.id}').get_data(as_text=True)
                    self.assertIn('Модератор', page)
                    self.assertNotIn('value="DELETE"', page)
                    self.assertEqual(asyncio.run(self.assistant.execute(row.id, 'DELETE')), 'REVIEW')
        self.assertEqual(self.telegram.deleted, [5])

    def test_edited_hidden_destination_cancels_pending_delete(self):
        self.setup_agent(mode='ASSIST', allow_delete=True, block_external_links=True, allowed_links='trusted.example')
        incoming = helpers.message(text='Page', entities=[MessageEntityTextUrl(0, 4, 'https://evil.example')])
        self.handle(self.event(incoming))
        decision = self.latest()
        self.assertEqual(decision.state, 'REVIEW')
        incoming.entities[0].url = 'https://trusted.example'
        state = asyncio.run(self.assistant.execute(decision.id, 'DELETE', created_at=decision.created_at.isoformat()))
        self.assertEqual(state, 'STALE')
        self.assertEqual(self.telegram.deleted, [])

    def test_author_allowlist_uses_verified_username_before_link_filter(self):
        self.setup_agent(mode='AUTO', allow_delete=True, block_external_links=True)
        path = f'/assistant/{self.agent.id}'
        data = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at,
                    agent_revision=str(self.agent.revision), section='moderation', allow_delete='on',
                    block_external_links='on', allowed_sender_usernames=' @TrustedUser \ntrusteduser, @Partner ')
        self.assertIn('tab=moderation', self.client.post(path, data=data).location)
        db.session.expire_all()
        self.assertEqual(self.agent.allowed_sender_usernames, 'trusteduser\npartner')
        identities = {22: 'TrustedUser', 24: 'other_user'}
        lookup = AsyncMock(side_effect=lambda sender: SimpleNamespace(id=sender, username=identities[sender]))
        with patch.object(self.telegram, 'get_entity', new=lookup, create=True):
            self.handle(self.event(helpers.message(1, 'https://external.example'), user_id=22))[1].assert_not_awaited()
            self.assertEqual((self.latest().state, self.latest().sender_role), ('IGNORED', 'ALLOWLISTED'))
            self.handle(self.event(helpers.message(2, '@TrustedUser https://external.example'), user_id=24))
        self.assertEqual(self.telegram.deleted, [2])

    def test_pending_delete_checks_current_username_again(self):
        self.setup_agent(mode='ASSIST', allow_delete=True, block_external_links=True,
                         allowed_sender_usernames='partner')
        lookup = AsyncMock(return_value=SimpleNamespace(id=22, username='previous_name'))
        with patch.object(self.telegram, 'get_entity', new=lookup, create=True):
            self.handle(self.event(helpers.message(text='https://external.example')))
            decision = self.latest()
            self.assertEqual(decision.state, 'REVIEW')
            lookup.return_value = SimpleNamespace(id=22, username='partner')
            self.assertEqual(asyncio.run(self.assistant.execute(decision.id, 'DELETE')), 'IGNORED')
        self.assertEqual(self.telegram.deleted, [])

    def test_allowlist_and_presets_save_without_overwriting_existing_rules(self):
        self.setup_agent()
        agent_id = self.agent.id
        endpoint = f'/assistant/{agent_id}'
        existing = AIModerationRule(agent_id=agent_id, title='Custom', example='Original', guidance='Keep it', action='DELETE')
        db.session.add(existing)
        db.session.commit()
        page = self.client.get(endpoint, query_string={'tab': 'moderation'})
        self.assertIn('Добавить готовые правила', page.get_data(as_text=True))
        form = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at)
        self.client.post(endpoint + '/moderation/presets', data=form)
        self.assertEqual(moderation_rules(agent_id), [])
        page = self.client.get(endpoint, query_string={'tab': 'moderation'}).get_data(as_text=True)
        self.assertIn('Включить готовые правила', page)
        self.assertNotIn('Добавить готовые правила', page)
        self.client.post(endpoint + '/moderation/presets', data={**form, 'enable_presets': 'on'})
        self.client.post(endpoint + '/moderation/presets', data={**form, 'enable_presets': 'on'})
        db.session.expire_all()
        self.assertEqual(AIModerationRule.query.count(), 3)
        self.assertEqual(existing.guidance, 'Keep it')
        self.assertEqual([row['action'] for row in moderation_rules(agent_id)], ['DELETE_BAN', 'DELETE_BAN'])
        self.assertFalse(self.agent.allow_delete or self.agent.allow_ban)
        page = self.client.get(endpoint, query_string={'tab': 'moderation'})
        self.assertIn('Готовые правила включены', page.get_data(as_text=True))
        self.client.post(endpoint, data={**form, 'agent_revision': str(self.agent.revision),
            'section': 'moderation', 'block_external_links': 'on', 'allowed_links': 'https://t.me/MyChannel'})
        db.session.expire_all()
        self.assertTrue(self.agent.block_external_links)
        self.assertEqual(self.agent.allowed_links, 't.me/mychannel')

    def test_upgrade_changes_only_the_untouched_builtin_rule(self):
        self.setup_agent()
        from models import AIAgent

        other = AIAgent(name='Другой агент', chat_id='-100200')
        db.session.add(other)
        db.session.flush()
        legacy = AIModerationRule(agent_id=self.agent.id, preset_key='recruitment', enabled=True,
                                  **LEGACY_RECRUITMENT_PRESET)
        custom = AIModerationRule(agent_id=other.id, preset_key='recruitment', enabled=True,
                                  **{**LEGACY_RECRUITMENT_PRESET, 'guidance': 'Моё правило'})
        db.session.add_all([legacy, custom])
        db.session.commit()
        revision = self.agent.revision
        upgrade_recruitment_preset()
        db.session.commit()
        upgrade_recruitment_preset()
        db.session.commit()
        self.assertEqual(legacy.action, 'DELETE_BAN')
        self.assertTrue(legacy.enabled)
        self.assertEqual(self.agent.revision, revision + 1)
        self.assertEqual((custom.action, custom.guidance), ('DELETE', 'Моё правило'))


if __name__ == '__main__':
    unittest.main()
