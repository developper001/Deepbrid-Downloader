from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class DeepbridAccountInfo:
    membership: str
    expiration_date: date
    days_remaining: int
    total_downloads: int
    bandwidth_used: str
    active_torrents: int
    nzbs: int


def parse_account_info(
    membership_payload: object,
    usage_payload: object,
    today: date | None = None,
) -> DeepbridAccountInfo:
    if not isinstance(membership_payload, dict):
        raise ValueError("Deepbrid returned invalid membership information.")
    if membership_payload.get("error", 0) not in (0, "0"):
        raise ValueError("Deepbrid could not load membership information.")
    membership = membership_payload.get("type")
    expiration = membership_payload.get("expiration")
    if not isinstance(membership, str) or not membership.strip():
        raise ValueError("Deepbrid returned membership information without a plan.")
    if not isinstance(expiration, str):
        raise ValueError("Deepbrid returned membership information without an expiry date.")
    try:
        expiration_date = date.fromisoformat(expiration)
    except ValueError as error:
        raise ValueError("Deepbrid returned an invalid membership expiry date.") from error
    if not isinstance(usage_payload, dict):
        raise ValueError("Deepbrid returned invalid account usage statistics.")

    def count(name: str) -> int:
        value = usage_payload.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"Deepbrid returned an invalid {name} statistic.")
        return value

    bandwidth = usage_payload.get("bandwidth")
    if not isinstance(bandwidth, str) or not bandwidth.strip():
        raise ValueError("Deepbrid returned an invalid bandwidth statistic.")

    return DeepbridAccountInfo(
        membership=membership.strip().title(),
        expiration_date=expiration_date,
        days_remaining=(expiration_date - (today or date.today())).days,
        total_downloads=count("downloads"),
        bandwidth_used=bandwidth.strip(),
        active_torrents=count("torrents"),
        nzbs=count("nzbs"),
    )
