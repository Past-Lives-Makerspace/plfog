#!/usr/bin/env zsh
# Print the #🐞-portal-ideas-and-bugs posts that still need triage, as a JSON array.
#
# A post is a message that starts a conversation: not a reply, not from a bot, not from Felix.
# It needs triage until Fog Bot has reacted to it with ✅, which step 5 does once Felix has
# decided it. Each post carries the replies to it and the messages of any thread started on it,
# so the discussion is read with it.
#
#   zsh .claude/skills/triage-discord-ideas-and-bugs-channel/discord_posts.zsh [days]   # default 60 days back
set -euo pipefail

set -a && source ~/Code/plfog/.env && set +a
API=https://discord.com/api/v10
AUTH="Authorization: Bot $DISCORD_BOT_TOKEN"
GUILD=933589656996565023
CHANNEL=${DISCORD_POSTS_CHANNEL:-1583489730220269569}  # #🐞-portal-ideas-and-bugs
FELIX=150063478210691081                               # covo
DAYS=${1:-60}
SINCE=$(date -u -d "-$DAYS days" +%Y-%m-%dT%H:%M:%S)

TMP=$(mktemp -d)
trap 'rm -rf $TMP' EXIT

# get <path> <file>: fetch one API page into a file, failing loudly.
get() {
  curl -sf -H "$AUTH" -o $2 "$API$1" || { print -u2 "discord_posts: GET $1 failed"; exit 1 }
}

# Page back through the channel until the window or the channel runs out.
n=0
before=''
while :; do
  get "/channels/$CHANNEL/messages?limit=100${before:+&before=$before}" $TMP/page$n.json
  (( $(jq length $TMP/page$n.json) == 0 )) && break
  before=$(jq -r '.[-1].id' $TMP/page$n.json)
  oldest=$(jq -r '.[-1].timestamp' $TMP/page$n.json)
  (( n += 1 ))
  [[ $oldest < $SINCE ]] && break
done
jq -s 'add // []' $TMP/page*.json > $TMP/all.json

# Threads started on a post hold the rest of its discussion.
print '[]' > $TMP/threads.json
for thread_id in $(jq -r '.[] | .thread.id // empty' $TMP/all.json); do
  get "/channels/$thread_id/messages?limit=100" $TMP/thread.json
  jq --arg t $thread_id --slurpfile m $TMP/thread.json '. + [{id: $t, messages: $m[0]}]' \
    $TMP/threads.json > $TMP/threads.new && mv $TMP/threads.new $TMP/threads.json
done

jq --arg since "$SINCE" --arg felix "$FELIX" --arg base "https://discord.com/channels/$GUILD/$CHANNEL" \
   --slurpfile threads $TMP/threads.json '
  def brief: {author: (.author.global_name // .author.username), at: .timestamp,
              text: .content, attachments: [.attachments[]?.url]};
  . as $all
  | [ .[] | select(.timestamp >= $since
                   and .type == 0
                   and (.author.bot | not)
                   and .author.id != $felix
                   and ([.reactions[]? | select(.emoji.name == "✅" and .me)] | length) == 0)
      | . as $p
      | brief + {id, link: "\($base)/\(.id)",
                 discussion: ([$all[] | select(.message_reference.message_id == $p.id)]
                              + [$threads[0][] | select(.id == $p.thread.id) | .messages[]]
                              | sort_by(.timestamp) | map(brief))} ]
  | sort_by(.at)' $TMP/all.json
