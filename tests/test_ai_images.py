import asyncio
from base64 import b64encode
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_ai_assistant as helpers
import test_features as fixtures
from ai_images import generate_picture, image_prompt, reserve_image
from models import AIAgent, AIDecision, AIImageQuota, db


class ImageGenerationTests(unittest.TestCase):
    setUp = fixtures.FeaturesTest.setUp
    tearDown = fixtures.FeaturesTest.tearDown
    setup_agent = helpers.AssistantTests.setup_agent
    event = helpers.AssistantTests.event
    latest = helpers.AssistantTests.latest

    async def submit(self, number, text, chat=-100123, sender=22):
        event = self.event(helpers.message(number, text, sender_id=sender), user_id=sender, chat_id=chat)
        await self.assistant.handle_message(self.account_id, self.telegram, event)
        if self.assistant.image_tasks:
            await asyncio.gather(*self.assistant.image_tasks)

    def setup_images(self):
        self.setup_agent(mode='AUTO', dialogue_enabled=True, image_generation_enabled=True, community_replies=False)
        self.telegram.get_me = AsyncMock(return_value=SimpleNamespace(username='RetroAgent'))
        self.telegram.send_file = AsyncMock()

    def test_username_requires_exact_handle_and_caches_lookup(self):
        self.setup_images()
        reply = helpers.decision_result(language='RUSSIAN', intent='CASUAL_CHAT', reply='Привет!')
        with patch('ai_assistant.analyze', new=AsyncMock(return_value=reply)) as analyze:
            asyncio.run(self.submit(1, '@RetroAgentOther привет'))
            self.assertFalse(analyze.call_args.args[1]['addressed_to_agent'])
            asyncio.run(self.submit(2, 'Привет, @retroagent!'))
            self.assertTrue(analyze.call_args.args[1]['addressed_to_agent'])
        self.telegram.get_me.assert_awaited_once()
        self.assertEqual(len(self.telegram.sent), 1)

    def test_picture_is_delivered_once_across_chats(self):
        self.setup_images()
        db.session.add(AIAgent(account_id=self.account_id, name='Second agent', chat_id='-100124',
                               mode='AUTO', consent=True, dialogue_enabled=True, image_generation_enabled=True))
        db.session.commit()
        reply = helpers.decision_result(language='RUSSIAN', intent='CASUAL_CHAT', reply='Понял запрос.')
        picture = BytesIO(b'picture')
        with (patch('ai_assistant.analyze', new=AsyncMock(return_value=reply)),
              patch('ai_assistant.generate_picture', new=AsyncMock(return_value=picture)) as generate):
            asyncio.run(self.submit(1, '@RetroAgent /картинка космический кот'))
            self.assertEqual(self.latest().state, 'SENT')
            self.telegram.send_file.assert_awaited_once_with(-100123, picture, reply_to=1)
            asyncio.run(self.submit(2, '@RetroAgent нарисуй туманное озеро', chat=-100124))
            generate.assert_awaited_once_with(self.app, 'космический кот')
        self.assertEqual(AIImageQuota.query.count(), 1)
        self.assertIn('24 часа', self.telegram.sent[-1][1])

    def test_edited_request_cancels_upload_and_keeps_quota(self):
        self.setup_images()
        reply = helpers.decision_result(intent='CASUAL_CHAT')

        async def revise(*args):
            self.telegram.messages[3].raw_text = 'Отменяю запрос'
            return BytesIO(b'picture')

        with (patch('ai_assistant.analyze', new=AsyncMock(return_value=reply)),
              patch('ai_assistant.generate_picture', side_effect=revise)):
            asyncio.run(self.submit(3, '@RetroAgent /image a castle'))
        self.assertEqual(AIDecision.query.one().state, 'STALE')
        self.telegram.send_file.assert_not_awaited()
        self.assertEqual(AIImageQuota.query.count(), 1)

    def test_generation_requires_auto_mode_and_safe_classification(self):
        self.setup_images()
        unsafe = helpers.decision_result(intent='CASUAL_CHAT', classification='UNKNOWN')
        with (patch('ai_assistant.analyze', new=AsyncMock(return_value=unsafe)) as analyze,
              patch('ai_assistant.generate_picture', new=AsyncMock()) as generate):
            asyncio.run(self.submit(4, '@RetroAgent /image a castle'))
            self.agent.mode = 'ASSIST'
            db.session.commit()
            analyze.return_value = helpers.decision_result(intent='CASUAL_CHAT')
            asyncio.run(self.submit(5, '@RetroAgent /image a castle'))
            self.assertFalse(analyze.call_args.args[1]['image_requested'])
            generate.assert_not_awaited()
        self.assertEqual(AIImageQuota.query.count(), 0)

    def test_quota_renews_after_24_hours_and_rejects_private_prompt(self):
        self.assertTrue(reserve_image('22'))
        db.session.commit()
        self.assertFalse(reserve_image('22'))
        quota = db.session.get(AIImageQuota, '22')
        quota.requested_at = datetime.utcnow() - timedelta(hours=24, seconds=1)
        db.session.commit()
        self.assertTrue(reserve_image('22'))
        db.session.commit()
        self.assertFalse(reserve_image('22'))
        self.assertIsNone(image_prompt('нарисуй карточку someone@example.org', '', ''))

    def test_openai_image_response_becomes_a_named_jpeg_upload(self):
        self.setup_images()
        sample, _ = fixtures.picture()
        sdk = SimpleNamespace(images=SimpleNamespace(generate=AsyncMock(
            return_value=SimpleNamespace(data=[SimpleNamespace(b64_json=b64encode(sample.getvalue()).decode('ascii'))]),
        )))
        context = AsyncMock()
        context.__aenter__.return_value = sdk
        with patch('ai_images.AsyncOpenAI', return_value=context):
            upload = asyncio.run(generate_picture(self.app, 'a castle'))
        self.assertEqual(upload.name, 'image.jpg')
        self.assertEqual(upload.read(2), b'\xff\xd8')
        sdk.images.generate.assert_awaited_once_with(model=self.app.config['OPENAI_IMAGE_MODEL'],
            prompt='a castle', n=1, size='1024x1024', quality='low', output_format='jpeg')


if __name__ == '__main__':
    unittest.main()
