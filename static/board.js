"use strict";

const visibleCount = 13;
const itemTextLimit = 56;
const board = document.querySelector("#feeds");
const refreshButton = document.querySelector("#refresh");
const notice = document.querySelector("#notice");
const cards = new Map();
const fullDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
let nextRefresh;
let busy = false;

function host(source) {
  try { return new URL(source).hostname.replace(/^www\./, ""); }
  catch { return source; }
}

function ageLabel(seconds) {
  if (seconds < 0) return "future";
  if (seconds < 60) return "now";
  if (seconds < 3600) return Math.floor(seconds / 60) + "m";
  if (seconds < 86400) return Math.floor(seconds / 3600) + "h";
  return Math.floor(seconds / 86400) + "d";
}

function shortHeadline(text, limit) {
  const chars = Array.from(text);
  if (chars.length <= limit) return text;
  const prefix = chars.slice(0, limit).join("");
  if (/\s/u.test(chars[limit])) return prefix.trimEnd();
  return prefix.replace(/\s+\S*$/u, "");
}

function setVisible(card) {
  const list = card.querySelector(".stories");
  const button = card.querySelector(".expand");
  const expanded = button.getAttribute("aria-expanded") === "true";
  const total = list.children.length;
  Array.from(list.children).forEach((li, i) => { li.hidden = !expanded && i >= visibleCount; });
  card.querySelector(".item-count").textContent = total > visibleCount && !expanded
    ? visibleCount + " of " + total + " headlines" : total + (total === 1 ? " headline" : " headlines");
  button.hidden = total <= visibleCount;
  button.textContent = expanded ? "Show less" : "Show more";
  button.title = (expanded ? "Show fewer headlines from " : "Show more headlines from ") + card.querySelector("h2").textContent;
  button.setAttribute("aria-label", button.title);
}

function newCard(index) {
  const card = document.querySelector("#feed-card").content.firstElementChild.cloneNode(true);
  const button = card.querySelector(".expand");
  const list = card.querySelector(".stories");
  list.id = "stories-" + index;
  button.setAttribute("aria-controls", list.id);
  button.addEventListener("click", () => {
    const expand = button.getAttribute("aria-expanded") !== "true";
    button.setAttribute("aria-expanded", String(expand));
    setVisible(card);
    list.scrollTop = expand ? list.children[visibleCount].offsetTop : 0;
  });
  return card;
}

function render(card, feed) {
  const domain = host(feed.source);
  const name = feed.title || domain;
  const heading = card.querySelector("h2");
  heading.textContent = name;
  heading.title = name === domain ? domain : name + " · " + domain;
  card.querySelector(".domain").textContent = domain;
  const words = name.match(/[\p{L}\p{N}]+/gu) || ["?"];
  const initials = words.length > 1 ? Array.from(words[0])[0] + Array.from(words[1])[0]
                                  : Array.from(words[0]).slice(0, 2).join("");
  card.querySelector(".monogram").textContent = initials.toUpperCase();

  const message = card.querySelector(".message");
  let text = "";
  if (feed.error) {
    text = feed.error;
    if (feed.fetched) text += " Last fetched " + fullDate.format(feed.fetched * 1000) + ".";
  } else if (!feed.fetched) {
    text = "Fetching headlines…";
  } else if (!feed.items.length) {
    text = "This feed has no linked headlines.";
  }
  message.textContent = text;
  message.title = text;
  message.hidden = !text;
  message.classList.toggle("problem", Boolean(feed.error));

  const rows = document.createDocumentFragment();
  for (const item of feed.items) {
    const li = document.createElement("li");
    const link = document.createElement("a");
    link.className = "article-link";
    link.href = item.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const seconds = item.published === null ? null : Date.now() / 1000 - item.published;
    const ageText = seconds === null ? "" : ageLabel(seconds);
    const title = document.createElement("span");
    title.className = "headline";
    title.textContent = shortHeadline(item.title, itemTextLimit - (ageText ? ageText.length + 1 : 0));
    link.title = item.title;
    if (title.textContent !== item.title) {
      link.setAttribute("aria-label", item.title);
    }
    link.append(title);
    li.append(link);
    if (item.discussion_url) {
      const discussion = document.createElement("a");
      const site = item.discussion_site || "Hacker News";
      discussion.className = "discussion-link";
      discussion.href = item.discussion_url;
      discussion.target = "_blank";
      discussion.rel = "noopener noreferrer";
      discussion.title = "View discussion on " + site;
      discussion.setAttribute("aria-label", site + " discussion for " + item.title);
      li.append(discussion);
    }
    if (seconds !== null) {
      const age = document.createElement("time");
      age.className = "age";
      age.dateTime = new Date(item.published * 1000).toISOString();
      age.title = fullDate.format(item.published * 1000);
      age.textContent = ageText;
      li.classList.toggle("recent", seconds >= 0 && seconds < 3 * 3600);
      li.append(age);
    }
    rows.append(li);
  }
  card.querySelector(".stories").replaceChildren(rows);
  setVisible(card);
}

async function getJSON(path) {
  const response = await fetch(path, { cache: "no-store" });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Could not open the feed board.");
  return result;
}

async function refresh(force = false) {
  if (busy) return;
  busy = true;
  clearTimeout(nextRefresh);
  refreshButton.disabled = true;
  const today = new Date();
  document.querySelector("#today").textContent = today.toLocaleDateString(undefined, {
    weekday: "short", month: "short", day: "numeric", year: "numeric"
  });
  let interval = 600;
  try {
    const data = await getJSON("/api/board");
    interval = data.interval;
    document.querySelector("#filepath").textContent = data.file;
    const filename = data.file.split(/[\\/]/).pop();
    document.querySelector("#filename").textContent = filename;
    const count = document.querySelector("#count");
    count.textContent = data.feeds.length + (data.feeds.length === 1 ? " source" : " sources");
    count.hidden = false;
    notice.hidden = Boolean(data.feeds.length);
    notice.textContent = data.feeds.length ? "" : "Add a feed URL to " + filename + ", save it, then refresh.";
    const sources = new Set(data.feeds.map(feed => feed.source));
    for (const [source, card] of cards) {
      if (!sources.has(source)) { card.remove(); cards.delete(source); }
    }
    const requests = data.feeds.map(async (feed, index) => {
      const card = cards.get(feed.source) || newCard(index);
      cards.set(feed.source, card);
      const listId = "stories-" + index;
      card.querySelector(".stories").id = listId;
      card.querySelector(".expand").setAttribute("aria-controls", listId);
      if (board.children[index] !== card) board.insertBefore(card, board.children[index] || null);
      render(card, feed);
      try {
        const params = new URLSearchParams({ url: feed.source });
        if (force) params.set("refresh", "1");
        const updated = await getJSON("/api/feed?" + params);
        render(card, updated);
      } catch (error) {
        render(card, { ...feed, error: error.message || "Could not update this feed." });
      }
    });
    await Promise.all(requests);
    document.querySelector("#status").textContent = "Feed check finished.";
  } catch (error) {
    notice.hidden = false;
    notice.textContent = error.message || "Could not refresh the board.";
  } finally {
    refreshButton.disabled = false;
    busy = false;
    nextRefresh = setTimeout(refresh, interval * 1000);
  }
}

refreshButton.addEventListener("click", () => refresh(true));
refresh();
