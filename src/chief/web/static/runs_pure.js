/* What a chat's settings and a profile say about a model and its effort. */
const EFFORT_FROM = {chat: "set for this chat", default: "follows the default",
  profile: "from its profile",
  config: "the model\u2019s own", "built-in": "built in"};
const noEffort = (model) => `${model} has no effort levels, so none is sent.`;

/* what a chat runs on, in its settings panel */
function chatRuns({model, follows, effort, source, sent}){
  return `Model: ${model} (${EFFORT_FROM[follows ? "default" : "chat"]})\n`
    + (sent ? `Effort: ${effort} (${EFFORT_FROM[source]})` : `Effort: ${noEffort(model)}`);
}
