import unittest

from terminus.replies import explain_reply, move_failed_note, no_account_reply, percent, status_reply, verdict


class RepliesTest(unittest.TestCase):
    def test_percent(self):
        for score, text in [(0.0, '0%'), (0.004, '0%'), (0.005, '1%'), (0.5, '50%'), (0.8996, '90%'), (0.9, '90%'),
                            (0.9001, '90.0%'), (0.9077, '90.8%'), (0.976, '97.6%'), (0.98, '98.0%'),
                            (0.996, '99.6%'), (0.9949, '99.5%'), (0.99949, '99.9%'), (0.99951, '100.0%'),
                            (1.0, '100.0%')]:
            self.assertEqual(percent(score), text, score)

    def test_verdict(self):
        self.assertEqual(verdict('bad + word', 0.993, True, 0.98), 'Found: "bad + word" — score: 99.3% :ban:')
        self.assertEqual(verdict('ordinary word', 0.0001, False, 0.98), 'Found: "ordinary word" — score: 0%')
        self.assertEqual(verdict('x', 0.976, True, 0.98), 'Found: "x" — score: 97.6%')
        self.assertEqual(verdict('x', 0.98, True, 0.98), 'Found: "x" — score: 98.0% :ban:')
        self.assertEqual(verdict('two\nlines  here', 0.1, False, 0.98), 'Found: "two lines here" — score: 10%')

    def test_suggest_close(self):
        self.assertEqual(verdict('x', 0.95, True, 0.98, 0.9), 'Found: "x" — score: 95.0% :-1:')
        self.assertEqual(verdict('x', 0.9, True, 0.98, 0.9), 'Found: "x" — score: 90% :-1:')
        self.assertEqual(verdict('x', 0.99, True, 0.98, 0.9), 'Found: "x" — score: 99.0% :ban:')
        self.assertEqual(verdict('x', 0.89, True, 0.98, 0.9), 'Found: "x" — score: 89%')
        self.assertEqual(verdict('x', 0.95, False, 0.98, 0.9), 'Found: "x" — score: 95.0%')
        self.assertEqual(verdict('x', 0.95, True, 0.98, 0.98), 'Found: "x" — score: 95.0%')
        self.assertEqual(
            explain_reply('Name', 'name', 'x', 0.95, True, 0.98, 'https://lichess.org', 0.9),
            '[Name](https://lichess.org/@/name?mod): Found: "x" — score: 95.0% :-1:')

    def test_no_ban_without_close(self):
        self.assertEqual(verdict('x', 0.99, False, 0.98), 'Found: "x" — score: 99.0%')
        self.assertEqual(verdict('x', 0.3, False, 0.2), 'Found: "x" — score: 30%')
        self.assertEqual(verdict('x', 0.6, True, 0.2), 'Found: "x" — score: 60% :ban:')

    def test_explain(self):
        self.assertEqual(
            explain_reply('BadName', 'badname', 'bad', 0.99, True, 0.98, 'https://lichess.org'),
            '[BadName](https://lichess.org/@/badname?mod): Found: "bad" — score: 99.0% :ban:')

    def test_other_texts(self):
        self.assertEqual(no_account_reply('Nobody'), 'No Lichess account: Nobody')
        self.assertEqual(move_failed_note('BadName', 'too old'), "Couldn't move the message about BadName: too old")
        self.assertEqual(status_reply(5, 4, False),
                         'Last 24 h: 5 accounts seen, 4 evaluated')
        self.assertEqual(status_reply(5, 5, True, 73.6),
                         'Last 24 h: 5 accounts seen, 5 evaluated (avg 74 s) / dry run')
        self.assertEqual(status_reply(5, 5, False, 0.4),
                         'Last 24 h: 5 accounts seen, 5 evaluated (avg 0 s)')
        self.assertEqual(status_reply(1, 1, True),
                         'Last 24 h: 1 account seen, 1 evaluated / dry run')
        self.assertEqual(status_reply(1, 1, True, None, '1.2.3'),
                         'Last 24 h: 1 account seen, 1 evaluated / dry run / version 1.2.3')
        self.assertEqual(status_reply(2, 1, False, None, '1.2.3'),
                         'Last 24 h: 2 accounts seen, 1 evaluated / version 1.2.3')
        self.assertEqual(status_reply(2, 1, True, 8.2, '1.2.3', (3400, 3100, True)),
                         'Last 24 h: 2 accounts seen, 1 evaluated (avg 8 s); '
                         'suspicious signups: 3400 seen, 3100 evaluated / dry run / version 1.2.3')
        self.assertEqual(status_reply(2, 1, False, None, None, (5, 5, False)),
                         'Last 24 h: 2 accounts seen, 1 evaluated; '
                         'suspicious signups (off): 5 seen, 5 evaluated')


if __name__ == '__main__':
    unittest.main()
