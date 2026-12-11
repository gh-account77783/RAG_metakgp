import type { Answer, Citation, Support } from "./types";

export interface AnswerPart { text: string; support: Support; sources: number[] }

/** The answer's sentences, with each citation as its number in the source list. */
export function answerParts(answer: Answer): AnswerPart[] {
  const numbers = new Map(answer.citations.map((citation, index) => [citation.citation_id, index + 1]));
  return (answer.sentences ?? []).map(sentence => ({
    text: sentence.text,
    // Only an explicit verdict counts. Anything else is shown as not checked.
    support: sentence.support === "supported" || sentence.support === "unsupported" ? sentence.support : "unchecked",
    sources: sentence.citation_ids.flatMap(identifier => numbers.get(identifier) ?? []),
  }));
}

/** The facts that led to a source found through connections, in words, or nothing. */
export function connectionSteps(citation: Citation): string[] {
  return (citation.connections ?? []).map(step =>
    `${step.subject} ${step.relation} ${step.object} (${step.display_name})`);
}

const plural = (count: number) => `${count} ${count === 1 ? "sentence" : "sentences"}`;

/** One plain line on how far to trust the answer, and whether it deserves a warning. */
export function supportSummary(parts: AnswerPart[]): {text: string; warning: boolean} {
  const count = (support: Support) => parts.filter(part => part.support === support).length;
  const unsupported = count("unsupported"), unchecked = count("unchecked");
  if (!unsupported && !unchecked)
    return {text: parts.length === 1 ? "The sentence is backed by its sources."
      : `All ${plural(parts.length)} are backed by their sources.`, warning: false};
  const found = [[count("supported"), "backed by sources"], [unsupported, "not backed by the cited sources"],
    [unchecked, "not checked"]] as const;
  return {text: found.filter(([number]) => number).map(([number, text], index) =>
    `${index ? number : plural(number)} ${text}`).join(" · ") + ".", warning: true};
}
