"""The exceptions a call through the Slack Web API client can raise.

slack_sdk raises SlackApiError for an ok=false answer and SlackRequestError for
a malformed request, both under SlackClientError. A transport failure is not
wrapped: WebClient re-raises what urllib raised, which is an OSError subclass
(URLError, socket timeout, ssl.SSLError, connection reset) or an
http.client.HTTPException (IncompleteRead, BadStatusLine). A handler around a
direct client call narrows to this tuple instead of `Exception`.
"""

from __future__ import annotations

from http.client import HTTPException

from slack_sdk.errors import SlackClientError

SLACK_CALL_ERRORS = (SlackClientError, OSError, HTTPException)
