/* What the General section and a chat's settings say in words. */
const EFFORT_FROM = {chat: "set for this chat", default: "follows the default",
  profile: "from its profile",
  config: "the model\u2019s own", "built-in": "built in"};
const noEffort = (model) => `${model} has no effort levels, so none is sent.`;
const followed = (count, chats) =>
  `${count} of ${chats} chat${chats === 1 ? " follows" : "s follow"} it.`;

/* the line under each default, from what GET /general sent */
function generalNotes({chats, model, effort, limit}){
  const on = `chats on ${model.value}`;
  return {
    model: followed(model.followers, chats),
    effort: !effort.sent ? noEffort(model.value)
      : (effort.value === "default"
        ? `Not set, so ${on} run on ${effort.now} (${EFFORT_FROM[effort.source]}). `
        : `For ${on} that have no effort of their own. `)
        + followed(effort.followers, chats),
    limit: limit && (limit.value ? "" : `Not set, so chats are shortened at ${limit.unset}. `)
      + followed(limit.followers, chats),
  };
}

/* what a chat runs on, in its settings panel */
function chatRuns({model, follows, effort, source, sent}){
  return `Model: ${model} (${EFFORT_FROM[follows ? "default" : "chat"]})\n`
    + (sent ? `Effort: ${effort} (${EFFORT_FROM[source]})` : `Effort: ${noEffort(model)}`);
}
