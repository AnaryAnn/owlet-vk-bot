import unittest
from unittest.mock import patch

import app
import website_store


class ReportNotificationTests(unittest.TestCase):
    @patch.object(app, 'vk_send_reliable')
    @patch.object(app, 'roll_artifact_direct', return_value={
        'dropped': True, 'artifact': {'name': 'Перо', 'description': 'Описание', 'vkPhoto': 'photo-1_2'}})
    def test_vk_overplan_confirmation_and_artifact(self, roll, send):
        app.send_report_confirmation_background(2000000002, '123', 'Тест', 30, 31, 'r', True)
        self.assertEqual(send.call_count, 2)
        confirmation = send.call_args_list[0].args[1]
        self.assertEqual(confirmation, '🦉 Данные сохранены!\nТест: план 30 🐭, факт 31 🐭')
        self.assertIn('Описание', send.call_args.args[1])
        self.assertEqual(send.call_args.kwargs['attachment'], 'photo-1_2')

    @patch.object(app, 'vk_send_reliable')
    def test_confirmation_precedes_failed_artifact(self, send):
        def fail(*args):
            self.assertEqual(send.call_count, 1)
            self.assertIn('Данные сохранены', send.call_args.args[1])
            raise TimeoutError('artifact unavailable')
        with patch.object(app, 'roll_artifact_direct', side_effect=fail):
            app.send_report_confirmation_background(2000000002, '123', 'Тест', 10, 6, 'r', True)
        self.assertEqual(send.call_count, 1)

    @patch.object(website_store.requests, 'post')
    def test_site_overplan_notification_and_same_payload_on_retry(self, post):
        post.return_value.json.return_value = {'response': 1}
        report = {'requestId': 'website-r', 'name': 'Тест', 'plan': 30, 'fact': 31,
                  'artifact': {'artifact': {'name': 'Перо', 'description': 'Описание'}}}
        website_store.send_notification(report)
        first = post.call_args.kwargs['data'].copy()
        website_store.send_notification(report)
        self.assertEqual(first, post.call_args.kwargs['data'])
        self.assertEqual(
            first['message'],
            '🦉 Данные внесены через сайт!\nТест: план 30 🐭, факт 31 🐭'
            '\n\n✨ Выпал артефакт: Перо\nОписание',
        )


if __name__ == '__main__':
    unittest.main()
