import { expect, it, vi } from 'vitest';
import {
	decideInboxAppAccess,
	decideInboxDataset,
	inboxLabels,
	isAppAccessInboxItem,
	isDatasetInboxItem,
	type AppAccessInboxItem,
	type InboxItem
} from './inbox';

it('recognizes role changes and slug-free revocations as app notifications, not dataset notifications', () => {
	const base = {
		id: 'notification-id',
		actor_type: 'system',
		actor: null,
		resource_type: null,
		resource_id: null,
		object_type: 'app_access',
		object_id: 'revision-id',
		title: '',
		preview: '',
		created_at: '0',
		seen_at: null,
		read_at: null
	} satisfies Omit<InboxItem, 'event_type' | 'data'>;
	const scope = { title: 'Sales Dashboard', revision: 'revision-id' };
	const outcomes: AppAccessInboxItem[] = [
		{
			...base,
			event_type: 'app_access.changed',
			data: { ...scope, slug: 'sales-dashboard', requested_role: 'viewer', status: 'changed' }
		},
		{
			...base,
			event_type: 'app_access.revoked',
			data: { ...scope, requested_role: 'editor', status: 'revoked' }
		}
	];

	for (const item of outcomes) {
		expect(isAppAccessInboxItem(item)).toBe(true);
		expect(isDatasetInboxItem(item)).toBe(false);
		expect(inboxLabels[item.event_type]).toBe(
			item.event_type === 'app_access.changed' ? 'App access changed' : 'App access revoked'
		);
	}
	const datasetRevocation = { ...base, event_type: 'dataset.revoked', data: {} };
	expect(isAppAccessInboxItem(datasetRevocation)).toBe(false);
	expect(isDatasetInboxItem(datasetRevocation)).toBe(true);
});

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

it('keeps full access lists and temporary failures retryable but closes a stale request', async () => {
	const replies = [
		Response.json({ detail: 'viewer_limit' }, { status: 422 }),
		Response.json({ detail: 'editor_limit' }, { status: 422 }),
		Response.json({ detail: 'invalid_request' }, { status: 422 }),
		new Response(null, { status: 503 }),
		Response.json({ status: 'approved' }),
		Response.json({ detail: 'request_stale' }, { status: 409 }),
		Response.json({ detail: 'catalog_conflict' }, { status: 409 }),
		Response.json({ status: 'approved' })
	];
	vi.stubGlobal('localStorage', { token: 'synthetic-token' });
	vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
		if (
			url !== '/api/v1/notifications/inbox/pending-item/app-access/approve' ||
			init.method !== 'POST' ||
			init.body
		) {
			return new Response(null, { status: 404 });
		}
		return replies.shift();
	});

	try {
		await expect(decideInboxAppAccess('pending-item', 'approve')).resolves.toBe('viewer_limit');
		await expect(decideInboxAppAccess('pending-item', 'approve')).resolves.toBe('editor_limit');
		await expect(decideInboxAppAccess('pending-item', 'approve')).rejects.toMatchObject({
			status: 422
		});
		await expect(decideInboxAppAccess('pending-item', 'approve')).rejects.toMatchObject({
			status: 503
		});
		await expect(decideInboxAppAccess('pending-item', 'approve')).resolves.toBe('approved');
		await expect(decideInboxAppAccess('pending-item', 'approve')).resolves.toBe('stale');
		await expect(decideInboxAppAccess('pending-item', 'approve')).rejects.toMatchObject({
			status: 409
		});
		await expect(decideInboxAppAccess('pending-item', 'approve')).resolves.toBe('approved');
	} finally {
		vi.unstubAllGlobals();
	}
});
