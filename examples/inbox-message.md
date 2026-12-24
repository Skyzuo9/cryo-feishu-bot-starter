---
from: feishu
source: feishu
feishu_chat_id: oc_ExampleChat
feishu_message_id: om_ExampleMessage
feishu_chat_type: group
feishu_sender: ou_ExampleSender
feishu_sender_name: Example User
feishu_mentions: Teammate=ou_ExampleMention
feishu_reply_to: om_ExampleParent
feishu_thread_id: omt_ExampleThread
---

@Teammate please check the latest run and reply here.

---
System note: sender display name: Example User
System note: thread context (chronological; use for follow-ups):
> [Example User] Starting the nightly verification run.
> [bot] Tracking run #42; will report when checks complete.
System note: quoted parent message (target of 'this/that/above'):
> [bot] Tracking run #42; will report when checks complete.
System note: mentioned users (use <at user_id="open_id">Name</at> to mention): Teammate=ou_ExampleMention
System note: reply ONLY to this exact message with:
```bash
printf '%s\n' "<reply>" | scripts/feishu-reply.sh oc_ExampleChat om_ExampleMessage --stdin
```
Do not reuse IDs from another message, and do not use cryo-agent send for Feishu replies.
