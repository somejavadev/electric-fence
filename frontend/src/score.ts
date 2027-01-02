import { html, nothing } from "lit";
import { MAX_TEXT, formatTime, truncate } from "./format.ts";
import { maskingIps } from "./mask.ts";
import { strings } from "./strings.ts";
import type { HomeAssistant, ScoreItem } from "./types.ts";

/** From these scores a tag is red or orange. */
const BAD = 75;
const WARN = 25;

/** The abuse score of an address as a tag; nothing without one. */
export function scoreTag(score: ScoreItem | null | undefined) {
  if (score === null || score === undefined) {
    return nothing;
  }
  const level = score.score >= BAD ? "bad" : score.score >= WARN ? "warn" : "";
  return html`<span class="tag ${level}"
    >${strings.score.tag(score.score)}</span
  >`;
}

/** What AbuseIPDB said, as one line. The provider is hidden while masking. */
export function scoreFacts(score: ScoreItem, hass: HomeAssistant) {
  const s = strings.score;
  const isp =
    score.isp === null || maskingIps() ? null : truncate(score.isp, MAX_TEXT);
  return html`${s.result(score.score, score.reports)}
  ${score.tor ? s.tor : nothing}
  ${
    isp === null
      ? nothing
      : html`${s.isp} <bdi title=${isp.full}>${isp.short}</bdi>.`
  }
  ${
    score.last_reported_at === null
      ? nothing
      : s.lastReported(formatTime(score.last_reported_at, hass))
  }
  ${s.checked(formatTime(score.checked_at, hass))}`;
}
