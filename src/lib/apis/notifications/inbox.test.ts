import { expect, it, vi } from 'vitest';
import { decideInboxDataset } from './inbox';

it('closes stale requests without treating a temporary failure as a decision', async () => {
	vi.stubGlobal('localStorage', { token: 'synthetic-token' });
	vi.stubGlobal(
		'fetch',
		vi
			.fn()
			.mockResolvedValueOnce(new Response(null, { status: 409 }))
			.mockResolvedValueOnce(new Response(null, { status: 502 }))
			.mockResolvedValueOnce(Response.json({ status: 'rejected' }))
	);
	try {
		await expect(decideInboxDataset('stale-item', 'approve')).resolves.toBe('stale');
		await expect(decideInboxDataset('pending-item', 'reject')).rejects.toThrow();
		await expect(decideInboxDataset('pending-item', 'reject')).resolves.toBe('rejected');
	} finally {
		vi.unstubAllGlobals();
	}
});
