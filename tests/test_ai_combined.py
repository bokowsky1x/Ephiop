import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import text
from telethon import errors
from telethon.tl.types import MessageEntityTextUrl

import test_ai_assistant as helpers
import test_ai_training as fixtures
from ai_assistant import policy
from ai_engine import analyze
from ai_examples import evaluate_replay, replay_snapshot
from ai_moderation import (CHAT_SPAM_PRESET, LEGACY_CHAT_SPAM_GUIDANCE, PROJECT_RULE_ID,
                           migrate_chat_spam, moderation_rules)
from models import AIAgent, AIDecision, AIExample, AIMessage, AIModerationRule, AIReplayRun, db


class CombinedClient(fixtures.BanClient):
    def __init__(self):
        super().__init__()
        self.operations, self.after_ban, self.delete_error = [], None, None

    async def edit_permissions(self, chat, user, **kwargs):
        self.operations.append('ban')
        result = await super().edit_permissions(chat, user, **kwargs)
        if self.after_ban:
            self.after_ban()
        return result

    async def delete_messages(self, chat, ids, **kwargs):
        self.operations.append('delete')
        if self.delete_error:
            raise self.delete_error
        result = await super().delete_messages(chat, ids, **kwargs)
        for value in ids:
            self.messages.pop(value, None)
        return result

    async def send_message(self, chat, body, **kwargs):
        self.operations.append('reply')
        if kwargs.get('reply_to') not in self.messages:
            raise errors.ReplyMessageIdInvalidError(None)
        return await super().send_message(chat, body, **kwargs)


class CombinedTests(unittest.TestCase):
    tearDown = fixtures.TrainingTests.tearDown
    event = fixtures.TrainingTests.event
    handle = fixtures.TrainingTests.handle
    latest = fixtures.TrainingTests.latest
    rule = fixtures.TrainingTests.rule
    rule_data = fixtures.TrainingTests.rule_data
    violation = fixtures.TrainingTests.violation
    active = fixtures.TrainingTests.active
    unclear = fixtures.TrainingTests.unclear
    training_data = fixtures.TrainingTests.training_data

    def setUp(self):
        fixtures.TrainingTests.setUp(self)
        self.telegram = CombinedClient()
        self.manager.clients[self.account_id] = self.telegram

    def prepare(self, mode='AUTO'):
        self.active()
        self.agent.mode = mode
        db.session.commit()
        return self.rule('DELETE_BAN')

    def combined(self, rule, num=1, **kwargs):
        return self.handle(self.event(helpers.message(num, 'Explicit rule violation', sender_id=22)), self.violation(rule, **kwargs))

    def test_combined_action_bans_then_deletes_exact_message_once(self):
        rule = self.prepare()
        event = self.event(helpers.message(sender_id=22))
        self.handle(event, self.violation(rule))
        row = self.latest()
        self.assertEqual(row.state, 'DELETED_BANNED')
        self.assertEqual((row.ban_status, row.delete_status), ('DONE', 'DONE'))
        self.assertEqual(self.telegram.operations, ['ban', 'delete'])
        self.assertEqual(self.telegram.deleted, [1])
        self.assertEqual(self.telegram.banned[0][1], 22)
        self.handle(event, self.violation(rule))
        asyncio.run(self.assistant.execute(row.id, 'DELETE_BAN', row.created_at.isoformat()))
        self.assertEqual(self.telegram.operations, ['ban', 'delete'])
        page = self.client.get(f'/assistant/{self.agent.id}?tab=deleted').get_data(as_text=True)
        self.assertIn('Удалено, автор заблокирован', page)
        self.assertIn('Бан: Подтверждено', page)

    def test_preset_package_runs_from_admin_settings_to_telegram_and_journal(self):
        self.active()
        path = f'/assistant/{self.agent.id}'
        form = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at)
        self.client.post(path + '/moderation/presets', data={**form, 'enable_presets': 'on'})
        db.session.expire_all()
        self.client.post(path, data={**form, 'section': 'moderation', 'agent_revision': str(self.agent.revision),
            'block_external_links': 'on', 'allowed_links': 'trusted.example', 'allow_delete': 'on', 'allow_ban': 'on'})
        db.session.expire_all()
        cases = (
            ('recruitment', 'Уборка и помощь по дому. По заказам пишите в личку', 'DELETED_BANNED'),
            ('earning_scam', 'Внесите $30 за оплачиваемые задания: https://spam.example', 'DELETED_BANNED'),
        )
        for message_id, (key, text, state) in enumerate(cases, 1):
            with self.subTest(rule=key):
                rule = AIModerationRule.query.filter_by(agent_id=self.agent.id, preset_key=key, enabled=True).one()
                sender_id = 20 + message_id
                event = self.event(helpers.message(message_id, text, sender_id=sender_id), user_id=sender_id)
                _, model = self.handle(event, self.violation(rule))
                self.assertIn(rule.id, {item['id'] for item in model.call_args.args[1]['moderation_rules']})
                self.assertEqual(self.latest().state, state, self.latest().result)
        ignored = helpers.decision_result(intent='SIMPLE_REACTION', action='IGNORE', reply='')
        self.handle(self.event(helpers.message(3, 'Это предупреждение о мошенниках'), user_id=24), ignored)
        self.assertEqual(self.latest().state, 'IGNORED')
        self.handle(self.event(helpers.message(4, 'https://trusted.example'), user_id=24), ignored)
        self.assertEqual(self.latest().state, 'IGNORED')
        self.handle(self.event(helpers.message(5, 'https://external.example'), user_id=24), ignored)
        self.assertEqual(self.latest().state, 'DELETED')
        self.assertTrue(self.latest().blocked_link)
        self.assertEqual(self.telegram.deleted, [1, 2, 5])
        self.assertEqual([item[1] for item in self.telegram.banned], [21, 22])
        self.assertEqual(self.telegram.sent, [])
        journal = self.client.get(path + '?tab=deleted').get_data(as_text=True)
        for label in ('Вакансии и реклама услуг', 'Мошеннический заработок', 'Фильтр ссылок'):
            self.assertIn(label, journal)

    def test_edited_message_is_moderated_and_duplicate_or_older_updates_are_ignored(self):
        self.active()
        path = f'/assistant/{self.agent.id}'
        self.client.post(path + '/moderation/presets', data=dict(
            csrf_token=self.csrf, agent_created_at=self.agent_created_at, enable_presets='on'))
        rule = AIModerationRule.query.filter_by(agent_id=self.agent.id, preset_key='earning_scam').one()
        ignored = helpers.decision_result(intent='SIMPLE_REACTION', action='IGNORE', reply='')
        posted = datetime.now(timezone.utc) - timedelta(seconds=40)
        original = self.event(helpers.message(text='Добрый день всем', date=posted, sender_id=22))
        harmless_edit = self.event(helpers.message(text='Добрый день всем!', date=posted,
            edit_date=posted + timedelta(seconds=10), sender_id=22))
        scam = self.event(helpers.message(text=rule.example, date=posted,
            edit_date=posted + timedelta(seconds=35), sender_id=22))

        async def dispatch(event):
            self.telegram.messages[event.message.id] = event.message
            return await self.manager._handle_ai_event(self.account_id, self.telegram, event)

        with patch('ai_assistant.analyze', new=AsyncMock(side_effect=[ignored, ignored, self.violation(rule)])) as model:
            for event in (original, harmless_edit, scam, scam):
                self.assertTrue(asyncio.run(dispatch(event)))
            late = self.event(helpers.message(text='Что нового?', date=posted,
                edit_date=posted + timedelta(seconds=20), sender_id=22))
            self.assertTrue(asyncio.run(dispatch(late)))
        self.assertEqual(model.await_count, 3)
        self.assertEqual([call.args[1]['message_edited'] for call in model.await_args_list], [False, True, True])
        self.assertEqual(self.latest().state, 'DELETED_BANNED')
        self.assertEqual(self.telegram.operations, ['ban', 'delete'])
        self.assertIn('После правки в Telegram', self.client.get(path + '?tab=deleted').get_data(as_text=True))

    def test_link_can_still_be_reviewed_after_failed_combined_analysis(self):
        self.prepare()
        self.agent.block_external_links = True
        db.session.commit()
        with patch('ai_assistant.analyze', new=AsyncMock(side_effect=ValueError('Unavailable'))):
            event = self.event(helpers.message(text='https://external.example', sender_id=22))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        row = self.latest()
        self.assertTrue(row.blocked_link)
        self.assertEqual((row.state, row.action), ('REVIEW', 'DELETE'))
        self.assertEqual(self.telegram.operations, [])
        asyncio.run(self.assistant.execute(row.id, 'DELETE', row.created_at.isoformat()))
        self.assertEqual(self.telegram.operations, ['delete'])

    def test_project_rule_uses_chat_identity_context_and_links_with_selected_action(self):
        self.active()
        path = f'/assistant/{self.agent.id}'
        values = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at, section='moderation',
                      allow_delete='on', allow_ban='on', project_name='Project A',
                      project_aliases=' Проект A \n A Official \n Проект A ', allowed_links='https://official.example')
        for action in ('DELETE', 'DELETE_BAN'):
            result = self.client.post(path, data={**values, 'agent_revision': str(self.agent.revision),
                                                  'project_moderation_action': action})
            self.assertIn('tab=moderation', result.location)
            db.session.expire_all()
            self.assertFalse(self.agent.block_external_links)
            self.assertEqual(self.agent.project_moderation_action, action)
            self.assertEqual(moderation_rules(self.agent.id)[0]['action'], action)
            if action == 'DELETE':
                ignored = helpers.decision_result(intent='SIMPLE_REACTION', action='IGNORE', reply='')
                _, model = self.handle(self.event(helpers.message(1, 'Проект A https://official.example')), ignored)
                payload = model.call_args.args[1]
                self.assertEqual(payload['project']['aliases'], ['Проект A', 'A Official'])
                self.assertEqual(payload['current_link_destinations'], [{'destination': 'official.example', 'allowed': True}])
                self.assertEqual(self.latest().state, 'IGNORED')
                _, model = self.handle(self.event(helpers.message(2, 'Project B')),
                    helpers.decision_result(intent='COMMUNITY_RULE_VIOLATION', classification='RULE_VIOLATION',
                                            action='DELETE', rule_ids=[PROJECT_RULE_ID], reply=''))
                self.assertNotIn('recent_messages', model.call_args.args[1])
                self.assertEqual(self.latest().state, 'DELETED')
        msg = helpers.message(3, 'Открыть', entities=[MessageEntityTextUrl(0, 7, 'https://competitor.example/go?secret=value')])
        _, model = self.handle(self.event(msg), helpers.decision_result(intent='COMMUNITY_RULE_VIOLATION',
            classification='RULE_VIOLATION', action='DELETE_BAN', rule_ids=[PROJECT_RULE_ID], reply=''))
        self.assertEqual(model.call_args.args[1]['current_link_destinations'], [{'destination': 'competitor.example', 'allowed': False}])
        self.assertEqual(self.latest().state, 'DELETED_BANNED')
        self.assertEqual(self.telegram.operations, ['delete', 'ban', 'delete'])

    def training_command(self, number=10, text='Спам', sender=45, target=1):
        return self.event(helpers.message(number, text, reply_to_msg_id=target), user_id=sender)

    def set_training_admin(self):
        self.agent.mode, self.agent.allow_delete, self.agent.allow_ban = 'ASSIST', True, True
        db.session.commit()
        path = f'/assistant/{self.agent.id}'
        result = self.client.post(path, data=dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at,
            agent_revision=str(self.agent.revision), section='moderation', allow_delete='on', allow_ban='on',
            training_admin_username=' @NightAdmin '))
        self.assertIn('tab=moderation', result.location)
        db.session.expire_all()
        self.assertEqual(self.agent.training_admin_username, 'nightadmin')
        self.telegram.get_entity = AsyncMock(return_value=SimpleNamespace(id=45))

    def test_admin_spam_reply_enforces_once_and_supplies_rule_to_next_analysis(self):
        self.set_training_admin()
        ignored = helpers.decision_result(intent='SIMPLE_REACTION', action='IGNORE', reply='')
        self.handle(self.event(helpers.message(text='Оплата за задания, обращайтесь @some_scam или https://other.example')), ignored)
        async def rights(chat, user):
            if user == 45:
                return SimpleNamespace(is_admin=True, is_creator=False, delete_messages=True, ban_users=True)
            return await original_permissions(chat, user)

        original_permissions = self.telegram.get_permissions
        self.telegram.get_permissions = rights
        command = self.training_command(text='/Spam')
        with patch('ai_assistant.analyze', new=AsyncMock()) as model:
            for _ in range(2):
                asyncio.run(self.manager._handle_ai_event(self.account_id, self.telegram, command))
            model.assert_not_awaited()
        db.session.expire_all()
        self.assertEqual(self.agent.training_admin_id, 45)
        self.assertEqual(self.telegram.operations, ['ban', 'delete'])
        self.assertEqual(self.latest().moderation_command_id, 10)
        self.assertIn('пример спама сохранён', self.latest().result)
        rule = AIModerationRule.query.filter_by(agent_id=self.agent.id, preset_key=CHAT_SPAM_PRESET).one()
        self.assertEqual((rule.action, rule.enabled), ('DELETE_BAN', True))
        self.assertIn('Оплата за задания', rule.example)
        self.assertNotIn('@some_scam', rule.example)
        self.assertNotIn('other.example', rule.example)
        _, model = self.handle(self.event(helpers.message(100, 'Оплата за задания, подробности в личку')), ignored)
        self.assertEqual(model.call_args.args[1]['moderation_rules'], moderation_rules(self.agent.id))
        self.assertEqual(model.call_args.args[1]['moderation_rules'][0]['id'], rule.id)

    def test_spam_from_linked_chat_is_learned_once_for_the_whole_agent(self):
        self.set_training_admin()
        other_chat = AIAgent(shared_agent_id=self.agent.id, chat_id='-100777', name=self.agent.name,
                             account_id=self.account_id, consent=True, mode='ASSIST', fallback_language='ENGLISH',
                             allow_delete=True, allow_ban=True, training_admin_id=99)
        unrelated = AIAgent(chat_id='-100999', name=self.agent.name, account_id=self.account_id,
                            consent=True, mode='OBSERVE')
        db.session.add_all([other_chat, unrelated])
        db.session.commit()
        original_permissions = self.telegram.get_permissions

        async def rights(chat, user):
            if user == 45:
                return SimpleNamespace(is_creator=True)
            return await original_permissions(chat, user)

        self.telegram.get_permissions = rights
        sample = 'Pay a fee before you can apply for this job'
        for chat_id, message_id in ((-100777, 1), (-100123, 2)):
            self.event(helpers.message(message_id, sample), chat_id=chat_id)
            command = self.event(helpers.message(20 + message_id, 'spam', reply_to_msg_id=message_id),
                                 user_id=45, chat_id=chat_id)
            self.handle(command)[1].assert_not_awaited()
        rule = AIModerationRule.query.filter_by(preset_key=CHAT_SPAM_PRESET).one()
        self.assertEqual(self.agent.training_admin_id, 45)
        self.assertEqual((rule.agent_id, rule.example), (self.agent.id, sample))
        self.assertEqual([action[0] for action in self.telegram.banned], [-100777, -100123])

        new_chat = AIAgent(shared_agent_id=self.agent.id, chat_id='-100555', name=self.agent.name,
                           account_id=self.account_id, consent=True, mode='OBSERVE')
        db.session.add(new_chat)
        db.session.commit()
        ignored = helpers.decision_result(intent='SIMPLE_REACTION', action='IGNORE', reply='')
        for chat_id in (-100123, -100777, -100555, -100999):
            event = self.event(helpers.message(50, 'Example to analyze'), chat_id=chat_id)
            model = self.handle(event, ignored)[1]
            rules = model.call_args.args[1]['moderation_rules']
            self.assertEqual([(row['id'], row['example']) for row in rules],
                             [] if chat_id == -100999 else [(rule.id, sample)])

    def test_linked_chats_use_the_new_primary_admin_and_check_rights_in_the_target_chat(self):
        self.set_training_admin()
        primary_id = self.agent.id
        primary_path = f'/assistant/{primary_id}'
        data = dict(csrf_token=self.csrf, agent_created_at=self.agent_created_at, agent_revision=str(self.agent.revision))
        self.client.post(primary_path + '/chats', data={**data, 'chat_id': '-100777'})
        child = AIAgent.query.filter_by(shared_agent_id=primary_id).one()
        child.training_admin_username, child.training_admin_id = 'nightadmin', 45
        self.agent.training_admin_id = 45
        db.session.commit()
        previous_revision = child.revision
        response = self.client.post(primary_path, data={**data, 'section': 'moderation',
            'allow_delete': 'on', 'allow_ban': 'on', 'training_admin_username': '@NewAdmin'})
        self.assertIn('tab=moderation', response.location)
        db.session.expire_all()
        self.assertGreater(child.revision, previous_revision)
        self.assertIsNone(self.agent.training_admin_id)
        page = self.client.get(f'/assistant/{child.id}?tab=moderation').get_data(as_text=True)
        self.assertIn('@newadmin', page)
        self.assertNotIn('@nightadmin', page)

        self.telegram.get_entity = AsyncMock(return_value=SimpleNamespace(id=46))
        can_moderate = False
        original_permissions = self.telegram.get_permissions

        async def rights(chat, user):
            if user == 46:
                return SimpleNamespace(is_creator=chat == -100777 and can_moderate)
            return await original_permissions(chat, user)

        self.telegram.get_permissions = rights
        self.event(helpers.message(1, 'Fake investment ad'), chat_id=-100777)
        for command_id, author in ((10, 45), (11, 46)):
            command = self.event(helpers.message(command_id, 'spam', reply_to_msg_id=1), user_id=author, chat_id=-100777)
            self.handle(command)[1].assert_not_awaited()
        self.assertEqual(self.telegram.operations, [])
        can_moderate = True
        command = self.event(helpers.message(12, 'спам', reply_to_msg_id=1), user_id=46, chat_id=-100777)
        self.handle(command)[1].assert_not_awaited()
        self.assertEqual(self.telegram.operations, ['ban', 'delete'])
        self.assertEqual(self.agent.training_admin_id, 46)
        rule = AIModerationRule.query.filter_by(preset_key=CHAT_SPAM_PRESET).one()
        self.assertEqual((rule.agent_id, rule.example), (primary_id, 'Fake investment ad'))

    def test_chat_spam_migration_preserves_examples_and_relinks_saved_tests(self):
        db.session.add_all([
            AIAgent(shared_agent_id=self.agent.id, chat_id='-100777', name='First linked chat'),
            AIAgent(shared_agent_id=self.agent.id, chat_id='-100888', name='Second linked chat'),
        ])
        db.session.flush()
        first, second = AIAgent.query.filter_by(shared_agent_id=self.agent.id).order_by(AIAgent.id).all()
        options = dict(preset_key=CHAT_SPAM_PRESET, guidance=LEGACY_CHAT_SPAM_GUIDANCE)
        primary_rule = self.rule('DELETE_BAN', example='Общий пример', **options)
        first_rule = self.rule('DELETE_BAN', agent_id=first.id, example='Общий пример\nРеклама подработки', **options)
        self.rule('DELETE_BAN', agent_id=second.id, example='Fake investment schemes', **options)
        example = AIExample(agent_id=first.id, title='Test rule', text='Реклама подработки',
                            test_rule_id=first_rule.id)
        db.session.add(example)
        db.session.commit()

        for _ in range(2):
            migrate_chat_spam()
            db.session.commit()
        rows = AIModerationRule.query.filter_by(preset_key=CHAT_SPAM_PRESET).all()
        self.assertEqual([row.id for row in rows], [primary_rule.id])
        self.assertEqual(rows[0].example.splitlines(), ['Общий пример', 'Реклама подработки', 'Fake investment schemes'])
        self.assertEqual(example.test_rule_id, primary_rule.id)
        self.assertEqual(replay_snapshot(self.app, first, example)['rules'], moderation_rules(second.id))

    def test_spam_command_requires_both_matching_account_and_current_rights(self):
        self.set_training_admin()
        self.event(helpers.message(text='Предположительный спам'))
        for sender in (44, 45):
            self.handle(self.training_command(10 + sender, sender=sender))[1].assert_not_awaited()
        self.assertIsNone(self.agent.training_admin_id)
        self.assertEqual(self.telegram.operations, [])
        self.assertFalse(AIModerationRule.query.count())

    def test_slash_spam_from_a_regular_member_only_removes_the_command(self):
        self.set_training_admin()
        self.agent.mode = 'AUTO'
        db.session.commit()
        self.event(helpers.message(1, 'Обычное сообщение'))
        self.handle(self.training_command(text='/spam', sender=44))[1].assert_not_awaited()
        self.assertEqual(self.telegram.operations, ['delete'])
        self.assertEqual(self.telegram.deleted, [10])
        self.assertFalse(AIModerationRule.query.count())

    def test_spam_command_cannot_ban_or_learn_from_allowlisted_author(self):
        self.set_training_admin()
        self.agent.allowed_sender_usernames = 'partner'
        db.session.commit()
        self.telegram.get_entity.side_effect = lambda peer: (SimpleNamespace(id=45) if isinstance(peer, str)
                                                              else SimpleNamespace(id=peer, username='partner'))
        original_permissions = self.telegram.get_permissions
        async def rights(chat, user):
            return SimpleNamespace(is_creator=True) if user == 45 else await original_permissions(chat, user)

        self.telegram.get_permissions = rights
        self.event(helpers.message(text='Сообщение автора из белого списка'))
        self.handle(self.training_command())[1].assert_not_awaited()
        self.assertEqual((self.latest().state, self.latest().sender_role), ('IGNORED', 'ALLOWLISTED'))
        self.assertFalse(self.telegram.operations or AIModerationRule.query.count())

    def test_spam_command_partial_action_does_not_teach_model(self):
        self.set_training_admin()
        original_permissions = self.telegram.get_permissions
        async def rights(chat, user):
            if user == 45:
                return SimpleNamespace(is_creator=True)
            return await original_permissions(chat, user)

        self.telegram.get_permissions = rights
        self.event(helpers.message(photo=SimpleNamespace(id=2), text=''))
        self.telegram.delete_error = errors.ChatAdminRequiredError(None)
        self.handle(self.training_command(text='Спам: объявление о платных заданиях'))[1].assert_not_awaited()
        self.assertEqual(self.latest().state, 'PARTIAL')
        self.assertEqual(self.telegram.operations, ['ban', 'delete'])
        self.assertFalse(AIModerationRule.query.count())

    def test_moderation_checker_protects_a_participant_who_reports_spam(self):
        rule = self.prepare()
        result = helpers.decision_result(intent='SPAM', classification='RULE_VIOLATION',
                                         action='DELETE_BAN', confidence=0.99, rule_ids=[rule.id], reply='')
        event = self.event(helpers.message(text='This is a scam warning. Please ignore the quoted offer.',
                                           reply_to_msg_id=99, sender_id=22))
        with patch('ai_engine.ask', new=AsyncMock(side_effect=[result, {'verdict': 'WRONG_CONTEXT'}])) as analyze:
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        self.assertEqual(analyze.call_args.args[1], 'community_moderation_check')
        self.assertEqual([row['id'] for row in analyze.call_args.args[3]['rules']], [rule.id])
        decision = self.latest()
        self.assertEqual((decision.state, decision.action), ('REVIEW', 'HUMAN_REVIEW'))
        self.assertIn('этого участника', decision.reason)
        self.assertEqual(self.telegram.operations, [])

    def test_both_opt_in_permissions_and_exact_matching_rule_are_required(self):
        rule = self.prepare()
        for delete, ban in ((False, True), (True, False)):
            self.agent.allow_delete, self.agent.allow_ban = delete, ban
            decision = SimpleNamespace(**self.violation(rule), has_image=False)
            self.assertEqual(policy(self.agent, decision, [])[0], 'REVIEW')
        self.agent.allow_delete, self.agent.allow_ban = True, True
        for action in ('DELETE', 'BAN'):
            decision = SimpleNamespace(**self.violation(rule, action=action), has_image=False)
            self.assertEqual(policy(self.agent, decision, [])[0], 'REVIEW')
        self.assertFalse(self.telegram.operations)

    def test_role_changes_during_analysis_are_checked_before_ban_or_delete(self):
        rule = self.prepare()

        async def analyze(*args):
            self.assertEqual(args[1]['sender_role'], 'MEMBER')
            self.telegram.target_admin = True
            return self.violation(rule)

        with patch('ai_assistant.analyze', new=AsyncMock(side_effect=analyze)):
            event = self.event(helpers.message(sender_id=22))
            asyncio.run(self.assistant.handle_message(self.account_id, self.telegram, event))
        row = self.latest()
        self.assertEqual((row.sender_role, row.state), ('MODERATOR', 'REVIEW'))
        self.assertFalse(self.telegram.operations)

    def test_high_confidence_vision_and_non_sensitive_category_are_required(self):
        rule = self.prepare()
        for extra, has_image in (({'confidence': 0.96}, False), ({'classification': 'PAYMENT_DATA'}, False), ({}, True)):
            decision = SimpleNamespace(**self.violation(rule, **extra), has_image=has_image)
            self.assertEqual(policy(self.agent, decision, [])[0], 'REVIEW')
        self.agent.vision = True
        decision = SimpleNamespace(**self.violation(rule), has_image=True)
        self.assertEqual(policy(self.agent, decision, [])[0], 'READY')

    def test_missing_actor_rights_or_target_admin_block_both_mutations(self):
        rule = self.prepare()
        for num, (delete, ban, admin) in enumerate(((False, True, False), (True, False, False), (True, True, True)), 1):
            self.telegram.can_delete, self.telegram.can_ban, self.telegram.target_admin = delete, ban, admin
            self.combined(rule, num)
            self.assertEqual(self.latest().state, 'REVIEW')
        self.assertFalse(self.telegram.operations)

    def test_unknown_ban_result_never_deletes_or_retries(self):
        rule = self.prepare()
        self.telegram.ban_error = TimeoutError('SECRET')
        self.combined(rule)
        row = self.latest()
        self.assertEqual(row.state, 'UNCERTAIN')
        self.assertEqual((row.ban_status, row.delete_status), ('UNCERTAIN', 'SKIPPED'))
        asyncio.run(self.assistant.execute(row.id, 'DELETE_BAN'))
        self.assertEqual(self.telegram.operations, ['ban'])
        self.assertNotIn('SECRET', row.result)

    def test_rejected_ban_never_deletes(self):
        rule = self.prepare()
        self.telegram.ban_error = errors.ChatAdminRequiredError(None)
        self.combined(rule)
        self.assertEqual(self.latest().state, 'ERROR')
        self.assertEqual((self.latest().ban_status, self.latest().delete_status), ('ERROR', 'SKIPPED'))
        self.assertEqual(self.telegram.operations, ['ban'])

    def test_deletion_failure_after_ban_is_visible_partial_and_never_repeated(self):
        rule = self.prepare()
        for num, error in enumerate((TimeoutError('SECRET'), errors.ChatAdminRequiredError(None)), 1):
            self.telegram.delete_error = error
            self.combined(rule, num)
            row = self.latest()
            self.assertEqual(row.state, 'PARTIAL')
            self.assertEqual(row.ban_status, 'DONE')
            self.assertEqual(row.delete_status, 'UNCERTAIN' if num == 1 else 'ERROR')
            self.assertNotIn('SECRET', row.result)
            asyncio.run(self.assistant.execute(row.id, 'DELETE_BAN'))
        self.assertEqual(self.telegram.operations, ['ban', 'delete', 'ban', 'delete'])
        page = self.client.get(f'/assistant/{self.agent.id}?tab=journal').get_data(as_text=True)
        self.assertIn('Выполнено частично', page)
        self.assertIn('Отказ Telegram', page)

    def test_stop_after_ban_cancels_deletion(self):
        rule = self.prepare()
        def stop():
            self.agent.mode = 'OFF'
            self.agent.revision += 1
            db.session.commit()
        self.telegram.after_ban = stop
        self.combined(rule)
        self.assertEqual(self.latest().state, 'PARTIAL')
        self.assertEqual(self.latest().delete_status, 'SKIPPED')
        self.assertEqual(self.telegram.operations, ['ban'])

    def test_edit_after_ban_cancels_deletion_and_preserves_progress(self):
        rule = self.prepare()
        def edit():
            self.telegram.messages[1].raw_text = 'Edited message'
        self.telegram.after_ban = edit
        self.combined(rule)
        self.assertEqual(self.latest().state, 'PARTIAL')
        self.assertEqual(self.latest().delete_status, 'SKIPPED')
        self.assertEqual(self.telegram.operations, ['ban'])

    def test_role_or_source_rechecks_do_not_escalate_ban_only_decisions(self):
        rule = self.rule('BAN')
        self.active()
        self.agent.mode = 'ASSIST'
        db.session.commit()
        self.handle(self.event(helpers.message(sender_id=22)), self.violation(rule))
        with self.assertRaises(ValueError):
            asyncio.run(self.assistant.execute(self.latest().id, 'DELETE_BAN'))
        self.assertFalse(self.telegram.operations)

    def test_cancel_during_second_step_records_partial_without_retry(self):
        rule = self.prepare()
        self.telegram.delete_error = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            self.combined(rule)
        self.assertEqual(self.latest().state, 'PARTIAL')
        self.assertEqual((self.latest().ban_status, self.latest().delete_status), ('DONE', 'UNCERTAIN'))
        asyncio.run(self.assistant.execute(self.latest().id, 'DELETE_BAN'))
        self.assertEqual(self.telegram.operations, ['ban', 'delete'])

    def test_assist_confirmation_executes_combined_via_same_guards(self):
        rule = self.prepare('ASSIST')
        self.combined(rule)
        row = self.latest()
        page = self.client.get(f'/assistant/{self.agent.id}?tab=review').get_data(as_text=True)
        self.assertIn('Удалить и заблокировать', page)
        data = dict(csrf_token=self.csrf, decision_created_at=row.created_at.isoformat(), action='DELETE_BAN')
        with patch('web.routes.assistant.run', side_effect=lambda coro, **kwargs: asyncio.run(coro)) as run:
            self.client.post(f'/assistant/decisions/{row.id}', data=data)
            run.assert_not_called()
            self.client.post(f'/assistant/decisions/{row.id}', data={**data, 'confirm': 'on'})
        db.session.expire_all()
        self.assertEqual(row.state, 'DELETED_BANNED')

    def test_training_violation_deletion_ban_and_combination_create_rules_not_unsafe_examples(self):
        for num, action in enumerate(('DELETE', 'BAN', 'DELETE_BAN'), 1):
            self.handle(self.event(helpers.message(num)), helpers.decision_result(intent='UNKNOWN', action='HUMAN_REVIEW', reply=''))
            row = self.latest()
            data = self.training_data(row, expected_action=action, expected_intent='SPAM', expected_classification='RULE_VIOLATION',
                confirm_rule='on', rule_enabled='on', text='Реклама стороннего сервиса', guidance='Настоящую рекламу удалять; цитату в жалобе не считать рекламой.')
            self.client.post(f'/assistant/{self.agent.id}/training/{row.id}', data=data)
            self.assertEqual(row.training_status, 'DONE')
            self.assertEqual(AIModerationRule.query.order_by(AIModerationRule.id.desc()).first().action, action)
        self.assertEqual(AIExample.query.count(), 0)
        self.assertEqual(AIModerationRule.query.count(), 3)
        self.assertFalse(self.agent.allow_delete or self.agent.allow_ban or self.telegram.operations)

    def test_training_rule_needs_explicit_confirmation_valid_category_and_anonymization(self):
        row = self.unclear()
        valid = self.training_data(row, expected_action='DELETE_BAN', expected_intent='SPAM', expected_classification='RULE_VIOLATION', confirm_rule='on')
        for extra in ({'confirm_rule': ''}, {'anonymized': ''}, {'expected_classification': 'PAYMENT_DATA'}, {'expected_intent': 'UNKNOWN'}):
            self.client.post(f'/assistant/{self.agent.id}/training/{row.id}', data={**valid, **extra})
            self.assertEqual(AIModerationRule.query.count(), 0)
            self.assertEqual(row.training_status, 'OPEN')
        self.client.post(f'/assistant/{self.agent.id}/training/{row.id}', data=valid)
        self.assertFalse(AIModerationRule.query.one().enabled)

    def test_moderation_crud_accepts_combined_action_and_never_enables_permissions(self):
        self.client.post(f'/assistant/{self.agent.id}/moderation/add', data=self.rule_data(action='DELETE_BAN'))
        self.assertEqual(AIModerationRule.query.one().action, 'DELETE_BAN')
        self.assertFalse(self.agent.allow_ban or self.agent.allow_delete)
        page = self.client.get(f'/assistant/{self.agent.id}?tab=moderation').get_data(as_text=True)
        self.assertIn('Удалить и заблокировать', page)

    def test_all_normal_replies_target_the_trigger_not_the_quoted_post(self):
        self.active()
        self.agent.dialogue_enabled = True
        self.agent.dialogue_alias = 'Арни'
        db.session.commit()
        self.handle(self.event(helpers.message(text='Арни, привет!', sender_id=22, reply_to_msg_id=99)),
                     helpers.decision_result(language='RUSSIAN', reply='Привет!'))
        self.assertEqual(self.telegram.sent[0][2]['reply_to'], 1)
        self.assertEqual(self.telegram.operations, ['reply'])

    def test_privacy_warning_replies_before_deletion_and_preserves_cooldown(self):
        self.active()
        self.handle(self.event(helpers.message(sender_id=22)), helpers.decision_result(
            intent='PAYMENT_DATA', classification='PAYMENT_DATA', action='DELETE'))
        self.assertEqual(self.telegram.operations, ['reply', 'delete'])
        self.assertEqual(self.telegram.sent[0][2]['reply_to'], 1)
        self.assertEqual(self.latest().state, 'DELETED')
        self.assertIsNotNone(self.agent.last_reply_at)

    def test_edit_during_warning_cancels_delete_without_sending_unthreaded_fallback(self):
        self.active()
        original = self.telegram.send_message
        async def changed(*args, **kwargs):
            result = await original(*args, **kwargs)
            self.telegram.messages[1].raw_text = 'Edited text'
            return result
        with patch.object(self.telegram, 'send_message', side_effect=changed):
            self.handle(self.event(helpers.message(sender_id=22)), helpers.decision_result(
                intent='PAYMENT_DATA', classification='PAYMENT_DATA', action='DELETE'))
        self.assertEqual(self.latest().state, 'PARTIAL')
        self.assertEqual(self.telegram.operations, ['reply'])

    def test_unknown_warning_still_deletes_once_and_never_replies_without_parent(self):
        self.active()
        with patch.object(self.telegram, 'send_message', new=AsyncMock(side_effect=TimeoutError())) as send:
            self.handle(self.event(helpers.message(sender_id=22)), helpers.decision_result(
                intent='PAYMENT_DATA', classification='PAYMENT_DATA', action='DELETE'))
        self.assertEqual(self.latest().state, 'DELETED')
        self.assertIn('не подтверждено', self.latest().result)
        send.assert_awaited_once()
        self.assertEqual(send.call_args.kwargs['reply_to'], 1)
        self.assertEqual(self.telegram.operations, ['delete'])

    def test_structured_analysis_and_replay_accept_combined_without_telegram(self):
        rule = self.prepare()
        result = self.violation(rule)
        with patch('ai_engine.ask', new=AsyncMock(return_value=result)):
            self.assertEqual(asyncio.run(analyze(self.app, {'language_profile': 'general'}))['action'], 'DELETE_BAN')
        sample = AIExample(agent_id=self.agent.id, title='Combined test', text='Explicit spam', expected={'action': 'DELETE_BAN'})
        db.session.add(sample)
        db.session.commit()
        snapshot = replay_snapshot(self.app, self.agent, sample)
        row = AIReplayRun(example_id=sample.id, request_token='mock', agent_revision=self.agent.revision,
            knowledge_revision=0, prompt_version=snapshot['version'], model='mock')
        db.session.add(row)
        db.session.commit()
        with patch('ai_examples.analyze', new=AsyncMock(return_value=result)):
            asyncio.run(evaluate_replay(self.app, row.id, row.created_at.isoformat(), snapshot))
        self.assertEqual(row.state, 'PASS')
        self.assertFalse(self.telegram.operations)

    def test_legacy_migration_and_restart_preserve_known_subaction_without_resuming(self):
        from config import Config
        from web.app import create_app
        with patch.object(Config, 'DATABASE_URL', 'sqlite:///' + (Path(self.temp.name) / 'combined-migration.db').as_posix()):
            old = create_app()
            with old.app_context():
                agent = AIAgent(name='Old', chat_id='-1001')
                db.session.add(agent)
                db.session.flush()
                db.session.add(AIDecision(agent_id=agent.id, message_id=1, fingerprint='x', agent_revision=0,
                    knowledge_revision=0, state='RUNNING', action='DELETE_BAN', ban_status='DONE', delete_status='RUNNING'))
                db.session.commit()
                db.session.remove()
                db.engine.dispose()
            recovered = create_app()
            with recovered.app_context():
                self.assertEqual(AIDecision.query.one().state, 'UNCERTAIN')
                self.assertEqual((AIDecision.query.one().ban_status, AIDecision.query.one().delete_status), ('DONE', 'UNCERTAIN'))
                for column in ('ban_status', 'delete_status'):
                    db.session.execute(text(f'ALTER TABLE ai_decisions DROP COLUMN {column}'))
                db.session.commit()
                db.session.remove()
                db.engine.dispose()
            migrated = create_app()
            with migrated.app_context():
                self.assertEqual(AIDecision.query.one().ban_status, '')
                self.assertEqual(AIDecision.query.one().delete_status, '')
                self.assertFalse(AIAgent.query.one().allow_ban)
                db.session.remove()
                db.engine.dispose()
