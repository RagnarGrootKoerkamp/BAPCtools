from typing import Any

from bapctools import bar, config
from bapctools.problem import Problem

# Perform slack actions for the selected problems (all, or the selected/current one).
# - create a slack channel
# - join slack channel
#
# Requires a 'user token' (https://api.slack.com/authentication/token-types).
# To obtain this token, create a new app (https://api.slack.com/apps) and add it to your workspace.
# Use the 'Bot User OAuth Token' under OAuth & Permissions.
# It can be passed as `--token <token>` or stored in `.bapctools.yaml` as `token: <token>`.


def call_slack_api(path: str, **kwargs: Any) -> dict[Any, Any]:
    import requests  # Slow import, so only import it inside this function.

    bar.verbose(f"Calling slack api {path}")
    result = requests.post(
        f"https://slack.com/api/{path}",
        {"token": config.args.token, **kwargs},
    )

    if not result.ok:
        bar.fatal(result.text)

    json = result.json()
    assert isinstance(json, dict)
    if not json.get("ok") and json.get("error") == "ratelimited":
        bar.fatal("Slack API rate limit exceeded. Try again later.")

    return json


def slack_api_list(path: str, key: str, **kwargs: Any) -> list[Any]:
    assert "cursor" not in kwargs
    kwargs.setdefault("limit", 200)
    ret = []
    while True:
        response = call_slack_api(path, **kwargs)
        if not response.get("ok"):
            bar.fatal(response.get("error", "Unknown"))
        ret.extend(response.get(key, []))
        cursor = response.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
        kwargs["cursor"] = cursor
    return ret


def get_channel_ids() -> dict[str, str]:
    channel_ids = {}
    for c in slack_api_list("conversations.list", "channels"):
        channel_ids[c["name"]] = c["id"]
    return channel_ids


def get_user_id(username: str) -> str:
    for m in slack_api_list("users.list", "members"):
        names = {
            m["name"],
            m["profile"]["real_name"],
            m["profile"]["display_name"],
            m["profile"]["real_name_normalized"],
        }
        names.discard("")
        if username in names:
            assert isinstance(m["id"], str)
            return m["id"]
    bar.fatal(f"User {username} not found")


# Function to create a slack channel for each problem
def create_slack_channels(problems: list[Problem]) -> None:
    for p in problems:
        create_slack_channel(p.name)


def create_slack_channel(name: str) -> None:
    response = call_slack_api("conversations.create", name=name)
    if response.get("ok"):
        bar.log(f"Created channel {name}")
    else:
        bar.error(response.get("error", "Unknown"))


def join_slack_channels(problems: list[Problem], username: str) -> None:
    userid = get_user_id(username)
    channel_ids = get_channel_ids()

    for p in problems:
        if p.name not in channel_ids:
            bar.error(f"No channel found for {p.name}")
            continue
        join_slack_channel(p.name, channel_ids[p.name], username, userid)


def join_slack_channel(channel_name: str, channel_id: str, username: str, userid: str) -> None:
    # The bot account invites the user to the channel.
    response = call_slack_api("conversations.invite", channel=channel_id, users=userid)
    if response.get("ok"):
        bar.log(f"Invited {username} to channel {channel_name}")
    elif response.get("error") == "already_in_channel":
        bar.log(f"{username} is already in channel {channel_name}")
    else:
        bar.error(response.get("error", "Unknown"))
