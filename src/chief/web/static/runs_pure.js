/* What a chat's settings and a profile say about a model and its effort. */
const EFFORT_FROM = {chat: "set for this chat", default: "follows the default",
  profile: "from its profile",
  config: "the model\u2019s own", "built-in": "built in"};
const noEffort = (model) => `${model} has no effort levels, so none is sent.`;

/* The profile picker of the panel and the message box. `chat` is the answer of
   /settings or a `composer` frame, which name these alike. */
const OTHER_MODEL = "other", PROFILE = "profile:";
/* no profile, and a model that is not the default's */
const oneOff = (chat) => !chat.profile && !!chat.model && chat.model !== chat.default_model;
const profileLabel = (chat) => chat.profile ?? `Default (${chat.default_profile})`;
const profileChoices = (chat) => [["", `Default (${chat.default_profile})`],
  ...chat.profiles.map((name) => [PROFILE + name, name]), [OTHER_MODEL, "Other model\u2026"]];
const profilePicked = (chat) => oneOff(chat) ? OTHER_MODEL
  : chat.profile ? PROFILE + chat.profile : "";
/* the values set in the chat itself, which a change to its profile won't reach */
const changedValues = (chat) => oneOff(chat) ? [] : [chat.model && "model",
  chat.effort && "effort", chat.autocompact && "shortening size"].filter(Boolean);
function changedWords(chat){
  const what = changedValues(chat);
  return what.length
    ? `${chat.profile ?? chat.default_profile}, ${listed(what)} changed here` : "";
}

/* what a chat runs on, in its settings panel */
function chatRuns({model, follows, profile, effort, source, sent}){
  const from = !follows ? "chat" : profile ? "profile" : "default";
  return `Model: ${model} (${EFFORT_FROM[from]})\n`
    + (sent ? `Effort: ${effort} (${EFFORT_FROM[source]})` : `Effort: ${noEffort(model)}`);
}
