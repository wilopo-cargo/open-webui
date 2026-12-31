import { describe, expect, it } from 'vitest';
import {
	buildOutputDisplayItems,
	foldOutputSteps,
	getToolApprovalFields
} from './structuredOutput';

describe('a job that Wilo hands to a thread', () => {
	const call = {
		type: 'function_call',
		call_id: 'call',
		name: 'work_in_thread',
		tool_type: 'builtin',
		tool_id: 'builtin:work_in_thread',
		status: 'completed',
		arguments: '{"task":"Rekap piutang"}'
	};
	const result = (value: object) => ({
		type: 'function_call_output',
		call_id: 'call',
		output: [{ type: 'input_text', text: JSON.stringify(value) }]
	});
	const said = {
		type: 'message',
		id: 'said',
		content: [{ type: 'output_text', text: 'Aku kerjain di thread.' }]
	};

	it('shows a card that stays in sight, and nothing when no thread started', () => {
		const started = { started: true, thread_id: 'thread', after: '', title: 'Rekap piutang' };
		const items = buildOutputDisplayItems([call, result(started), said]);
		expect(items[0]).toEqual({
			type: 'wilo_thread',
			id: 'wilo-thread:call',
			threadId: 'thread',
			after: '',
			title: 'Rekap piutang'
		});
		expect(foldOutputSteps(items)).toEqual(items);
		const refused = buildOutputDisplayItems([
			call,
			result({ started: false, error: 'Busy' }),
			said
		]);
		expect(refused.map(({ type }) => type)).toEqual(['message']);
	});

	it('only trusts the app itself, not another tool with the same name', () => {
		const other = { ...call, tool_type: 'mcp', tool_id: undefined };
		const items = buildOutputDisplayItems([
			other,
			result({ started: true, thread_id: 'thread' }),
			said
		]);
		expect(items.map(({ type }) => type)).toEqual(['detail_single', 'message']);
	});
});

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
