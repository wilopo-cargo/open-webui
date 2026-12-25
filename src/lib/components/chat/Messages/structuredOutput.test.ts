import { describe, expect, it } from 'vitest';
import { getToolApprovalFields } from './structuredOutput';

describe('getToolApprovalFields', () => {
	it('shows characters that would hide or reorder what someone approves', () => {
		const note = 'bayar \u202E000.1\u202C ke\u200B PT\u2028Contoh\u0007\nbaris dua 🚢 私';
		expect(getToolApprovalFields(JSON.stringify({ note }))).toEqual([
			{
				label: 'Note',
				value: 'bayar [U+202E]000.1[U+202C] ke[U+200B] PT[U+2028]Contoh[U+0007]\nbaris dua 🚢 私'
			}
		]);
	});
});
