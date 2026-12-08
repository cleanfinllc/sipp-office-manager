---
id: router_classify_intent_user
task: routing
description: >-
  The user turn of intent routing: recent conversation (preformatted, may be
  empty) and the message to classify.
variables: [history, message]
---
{% if history %}Conversation so far:
{{ history }}

{% endif %}New message to classify: {{ message }}
