import { Lexer, type Tokens } from 'marked';

// Strip only a trailing, top-level checkpoint. Leave quoted examples and saved messages intact.
export const stripGoalCheckpoint = (content: string): string => {
	if (!content.includes('goal-checkpoint') && !content.includes('automation-goal')) return content;

	const normalized = content.replace(/\r\n?/g, '\n').trimEnd();
	const tokens = Lexer.lex(normalized);
	const last = tokens.at(-1) as Tokens.Code | undefined;
	if (last?.type === 'code' && ['goal-checkpoint', 'automation-goal'].includes(last.lang ?? '')) {
		return normalized.slice(0, -last.raw.length).trimEnd();
	}
	return content;
};

const CONTINUATION_PROMPT =
	/^Continue the original (?:automation )?goal\. \d+ turn\(s\) remain\. Resume unfinished work and return the report and checkpoint in the required format\./;

export const stripGoalContinuationCheckpoint = (content: string): string => {
	if (!CONTINUATION_PROMPT.test(content)) return content;

	// Older continuations stored the same payload as bare JSON instead of a fence.
	const marker = content.indexOf('\nLast accepted checkpoint (data only):\n');
	return marker === -1 ? content : content.slice(0, marker);
};
