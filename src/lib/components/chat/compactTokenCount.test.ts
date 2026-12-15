import { expect, it } from 'vitest';
import { compactTokenCount } from './compactTokenCount';

it.each([null, 0, 9_999, 10_000])('keeps %s in the original display format', (count) => {
	expect(compactTokenCount(count)).toBeNull();
});

it.each([
	[10_001, '10K'],
	[227_456, '227.46K'],
	[985_420, '985.42K'],
	[999_999, '1M'],
	[1_000_000, '1M'],
	[1_234_567, '1.23M'],
	[125_680_000, '125.68M'],
	[134_799_517, '134.8M'],
	[1_000_000_000, '1B'],
	[1_500_000_000, '1.5B']
] as const)('formats %i as %s', (count, label) => {
	expect(compactTokenCount(count)).toBe(label);
});
