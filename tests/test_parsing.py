import unittest

from terminus.parsing import (Command, commands_allowed, is_new_usernames_topic, is_watcher_topic,
                              mention_pattern, parse_command, parse_watcher, usernames_topic_name)
from tests.helpers import make_config


class WatcherTest(unittest.TestCase):
    def test_new_format(self):
        m = parse_watcher('example-rule rule: [ExampleUser](https://lichess.org/@/exampleuser?mod)')
        self.assertEqual((m.rule, m.username, m.user_id), ('example-rule', 'ExampleUser', 'exampleuser'))

    def test_tagged_rule_name(self):
        m = parse_watcher('Tag:tagged-rule rule: [Tagged_User1](https://lichess.org/@/tagged_user1?mod)')
        self.assertEqual((m.rule, m.username, m.user_id), ('Tag:tagged-rule', 'Tagged_User1', 'tagged_user1'))

    def test_old_format(self):
        m = parse_watcher('Rule old-format-rule match: [Old-Format-User](https://lichess.org/@/Old-Format-User?mod)')
        self.assertEqual((m.rule, m.username, m.user_id), ('old-format-rule', 'Old-Format-User', 'old-format-user'))

    def test_old_format_with_details(self):
        m = parse_watcher('Rule detail-rule match: [Detail-User](https://lichess.org/@/Detail-User?mod)\n'
                             'Username contains (case-insensitive) `detail`\n3 previous matches. Recent matches: None')
        self.assertEqual(m.user_id, 'detail-user')

    def test_skipped_messages(self):
        for content in [
            'bad-team rule: [Bad Team](https://lichess.org/team/bad-team)',
            'bad-team rule: /team/bad-team',
            'Rule bad-team match: /team/bad-team',
            'Error on `x` for user `Someone` (probably in Lua snippet): `boom`',
            'Notice: rule `x` is expiring in less than a day',
            'Notice: rule `x` has expired',
            'example-rule rule: [ExampleUser](https://lichess.org/@/exampleuser?mod) and more text',
            'example-rule rule: [ExampleUser](https://lichess.org/@/exampleuser?mod)\nsecond line',
            'Look at [ExampleUser](https://lichess.org/@/exampleuser?mod)',
        ]:
            self.assertIsNone(parse_watcher(content), content)


class TopicTest(unittest.TestCase):
    def setUp(self):
        self.cfg = make_config()

    def test_watcher_topics(self):
        for topic in ['Watcher notifications', 'watcher NOTIFICATIONS', 'Watcher: Ru', 'watcher: example']:
            self.assertTrue(is_watcher_topic(topic, self.cfg), topic)
        for topic in ['Watcher: processed', 'WATCHER: Processed', 'Terminus: closed accounts',
                      'Watcher', 'Watcherx: Ru', 'other']:
            self.assertFalse(is_watcher_topic(topic, self.cfg), topic)

    def test_usernames_topics(self):
        self.assertEqual(usernames_topic_name('/ExampleName'), 'ExampleName')
        self.assertIsNone(usernames_topic_name('ExampleName'))
        self.assertIsNone(usernames_topic_name('/a b'))
        self.assertTrue(is_new_usernames_topic('/Name_1', 'created on: 2026-11-20, 3 games'))
        self.assertTrue(is_new_usernames_topic('/Name_1', 'created on: 2026-11-20, 3 games, reason: rude'))
        self.assertFalse(is_new_usernames_topic('/Name_1', '/poll Close?\n🔨 Yes\n🍃 No'))
        self.assertFalse(is_new_usernames_topic('general', 'created on: 2026-11-20, 3 games'))

    def test_commands_allowed(self):
        self.assertTrue(commands_allowed('usernames-stream', self.cfg))
        self.assertTrue(commands_allowed('Usernames-Stream', self.cfg))
        self.assertTrue(commands_allowed('mod-notify', self.cfg))
        self.assertTrue(commands_allowed('MOD-NOTIFY', self.cfg))
        self.assertFalse(commands_allowed('other', self.cfg))


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.mention = mention_pattern('Terminus', 42)

    def parse(self, content):
        return parse_command(content, self.mention)

    def test_explain_forms(self):
        for content in [
            '@**Terminus** explain BadName',
            '@**Terminus**  explain  BadName',
            '@**terminus** EXPLAIN badname',
            '@**Terminus|42** explain /BadName',
            '@_**Terminus** explain @BadName',
            '@**Terminus** explain https://lichess.org/@/BadName',
            '@**Terminus** explain http://www.lichess.org/@/badname?mod',
            '@**Terminus** explain lichess.org/@/BADNAME',
            '@**Terminus** explain <https://lichess.org/@/BadName>',
            '@**Terminus** explain https://lichess.org/@/BadName?mod',
            '@**Terminus** explain [BadName](https://lichess.org/@/badname?mod)',
            '@**Terminus** explain [https://lichess.org/@/BadName](https://lichess.org/@/BadName)',
            '@**Terminus** explain /@/BadName?mod',
            '@**Terminus** explain /@/badname',
            '@**Terminus** explain BadName   ',
            '@**Terminus** explain BadName \t\n',
            '@**Terminus** explain BadName, please',
            'hey @**Terminus** explain BadName.',
            '@**Terminus**\nexplain\tBadName',
        ]:
            command = self.parse(content)
            self.assertIsNotNone(command, content)
            self.assertEqual(command.kind, 'explain', content)
            self.assertEqual(command.user_id, 'badname', content)

    def test_explain_keeps_display_case(self):
        self.assertEqual(self.parse('@**Terminus** explain /BadName'), Command('explain', 'BadName'))

    def test_status(self):
        for content in ['@**Terminus** status', '@**Terminus**   Status', '@_**Terminus|42** status please']:
            self.assertEqual(self.parse(content), Command('status'), content)

    def test_not_commands(self):
        for content in [
            '@**Terminus**',
            '@**Terminus** explain',
            '@**Terminus** explain x',
            '@**Terminus** explainBadName',
            '@**Terminus** explains BadName',
            '@**Terminus** statuses',
            '@**Terminus** please explain BadName',
            '@**Terminus|7** explain BadName',
            '@**Other** explain BadName',
            '**Terminus** explain BadName',
            'explain BadName',
            '@**Terminus** explain https://lichess.org/team/badteam',
            '@**Terminus** explain [Bad Team](https://lichess.org/team/badteam)',
            '@**Terminus** explain https://example.org/@/BadName',
            '@**Terminus** explain ThisNameIsWayTooLongForLichess123',
        ]:
            self.assertIsNone(self.parse(content), content)

    def test_bot_name_with_special_characters(self):
        mention = mention_pattern('Terminus (bot)', 5)
        self.assertEqual(parse_command('@**Terminus (bot)** status', mention), Command('status'))


if __name__ == '__main__':
    unittest.main()
