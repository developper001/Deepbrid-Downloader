from __future__ import annotations

import unittest
from datetime import date

from src.account_info import parse_account_info


class AccountInfoTests(unittest.TestCase):
    def test_parse_account_info_combines_membership_and_usage(self) -> None:
        info = parse_account_info(
            {"type": "premium", "expiration": "2027-01-03", "error": 0},
            {
                "downloads": 12,
                "bandwidth": "194 GB",
                "torrents": 5,
                "nzbs": 1,
            },
            today=date(2027, 1, 1),
        )

        self.assertEqual(info.membership, "Premium")
        self.assertEqual(info.expiration_date, date(2027, 1, 3))
        self.assertEqual(info.days_remaining, 2)
        self.assertEqual(info.total_downloads, 12)
        self.assertEqual(info.bandwidth_used, "194 GB")
        self.assertEqual(info.active_torrents, 5)
        self.assertEqual(info.nzbs, 1)

    def test_parse_account_info_rejects_invalid_membership_or_usage(self) -> None:
        valid_membership = {"type": "premium", "expiration": "2027-01-03", "error": 0}
        valid_usage = {
            "downloads": 12,
            "bandwidth": "194 GB",
            "torrents": 5,
            "nzbs": 1,
        }
        cases = (
            ({"type": "", "expiration": "2027-01-03"}, valid_usage, "without a plan"),
            (
                {"type": "premium", "expiration": "not-a-date"},
                valid_usage,
                "invalid membership expiry date",
            ),
            (
                valid_membership,
                {**valid_usage, "downloads": True},
                "invalid downloads statistic",
            ),
            (
                valid_membership,
                {**valid_usage, "bandwidth": ""},
                "invalid bandwidth statistic",
            ),
        )

        for membership, usage, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                parse_account_info(membership, usage)
