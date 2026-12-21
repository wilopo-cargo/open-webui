import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import {
	catalogDetails,
	catalogGrants,
	catalogMembers,
	changeCatalogMember,
	listCatalog,
	openCatalogApp,
	requestCatalogAccess,
	searchCatalog,
	sortCatalog,
	type RequestedRole
} from './index';

const stock = { id: '00000000-0000-4000-8000-000000000001', title: 'Stock Trace' };
const dispatch = { id: '00000000-0000-4000-8000-000000000002', title: 'Dispatch' };
const sameTitle = { id: '00000000-0000-4000-8000-000000000003', title: 'Stock Trace' };

beforeEach(() => {
	vi.stubGlobal('localStorage', { token: 'synthetic-token' });
});

afterEach(() => {
	vi.unstubAllGlobals();
});

it('fails a broken continuation and retries from the start without losing equal titles', async () => {
	let broken = true;
	vi.stubGlobal('fetch', async (input: string, init: RequestInit) => {
		const url = new URL(input, 'https://webui.example');
		if (
			url.pathname !== '/api/v1/sites/catalog' ||
			url.searchParams.get('scope') !== 'all' ||
			new Headers(init.headers).get('Authorization') !== 'Bearer synthetic-token'
		) {
			return new Response(null, { status: 403 });
		}
		const after = url.searchParams.get('after');
		if (!after) return Response.json({ items: [stock, dispatch], next: dispatch.id });
		if (after !== dispatch.id) return new Response(null, { status: 400 });
		if (broken) return new Response(null, { status: 503 });
		return Response.json({ items: [sameTitle], next: null });
	});

	const signal = new AbortController().signal;
	await expect(listCatalog('all', signal)).rejects.toMatchObject({ status: 503 });
	broken = false;
	const items = await listCatalog('all', signal);
	const sorted = sortCatalog(items.reverse(), 'en-US');
	expect(sorted).toEqual([dispatch, stock, sameTitle]);
	expect(searchCatalog(sorted, ' STOCK ', 'en-US')).toEqual([stock, sameTitle]);
	expect(searchCatalog(sorted, dispatch.id, 'en-US')).toEqual([]);
});

it('opens a restricted listing without requesting access until the viewer confirms', async () => {
	let pending: RequestedRole | null = null;
	const prefix = `/api/v1/sites/catalog/${stock.id}`;
	vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
		if (path === `${prefix}/open` && init.method === 'GET') {
			return Response.json(pending ? { status: 'pending', pending_role: pending } : { status: 'restricted' });
		}
		if (path === `${prefix}/request` && init.method === 'POST') {
			const body = JSON.parse(String(init.body));
			if (body.confirmation !== true || Object.keys(body).length !== 2 || !body.role) {
				return new Response(null, { status: 400 });
			}
			pending = body.role;
			return Response.json({ status: 'pending', pending_role: pending });
		}
		return new Response(null, { status: 404 });
	});

	const signal = new AbortController().signal;
	await expect(openCatalogApp(stock.id, signal)).resolves.toEqual({ status: 'restricted' });
	for (const role of ['viewer', 'editor'] as const) {
		const expected = { status: 'pending', pending_role: role };
		await expect(requestCatalogAccess(stock.id, role, signal)).resolves.toEqual(expected);
		await expect(openCatalogApp(stock.id, signal)).resolves.toEqual(expected);
	}
	await expect(openCatalogApp(dispatch.id, signal)).rejects.toMatchObject({ status: 404 });
});

it('loads grants by ID and checks pending upgrades without opening either same-title app', async () => {
	const prefix = '/api/v1/sites/catalog';
	const signal = new AbortController().signal;
	const url = 'https://stock.example.org/';
	const grant = { id: sameTitle.id, role: 'viewer', url };
	const details = { status: 'allowed', role: 'viewer', url, owner: 'alice@example.org', pending_role: 'editor' };
	const ids = [stock.id, sameTitle.id];
	vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
		expect(init.signal).toBe(signal);
		if (path === `${prefix}/access` && init.method === 'POST') {
			expect(JSON.parse(String(init.body))).toEqual({ ids });
			return Response.json({ items: [grant] });
		}
		if (path === `${prefix}/${sameTitle.id}/details` && init.method === 'GET') {
			return Response.json(details);
		}
		return new Response(null, { status: 404 });
	});
	await expect(catalogGrants(ids, signal)).resolves.toEqual([grant]);
	await expect(catalogDetails(sameTitle.id, signal)).resolves.toEqual(details);
	await expect(catalogDetails(stock.id, signal)).rejects.toMatchObject({ status: 404 });
});

it('loads member roles and exclusions without changing app access', async () => {
	const signal = new AbortController().signal;
	const roster = {
		owner: 'alice@wilopocargo.id',
		company_wide: true,
		members: [
			{ email: 'bob@wilopocargo.id', role: 'editor' },
			{ email: 'carol@wilopocargo.id', role: 'viewer' },
			{ email: 'dave@wilopocargo.id', role: 'revoked' }
		]
	};
	vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
		expect(path).toBe(`/api/v1/sites/catalog/${stock.id}/members`);
		expect(init.method).toBe('GET');
		expect(init.body).toBeUndefined();
		expect(init.signal).toBe(signal);
		return Response.json(roster);
	});

	await expect(catalogMembers(stock.id, signal)).resolves.toEqual(roster);
});

it.each([
	['viewer', 'editor'],
	['editor', 'viewer'],
	['viewer', 'revoked']
] as const)('changes %s access to %s with a confirmed current role', async (currentRole, role) => {
	const signal = new AbortController().signal;
	vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
		expect(path).toBe(`/api/v1/sites/catalog/${stock.id}/members`);
		expect(init.method).toBe('POST');
		expect(init.signal).toBe(signal);
		expect(JSON.parse(String(init.body))).toEqual({
			email: 'bob@wilopocargo.id',
			current_role: currentRole,
			role,
			confirmation: true
		});
		return Response.json({ status: 'updated' });
	});

	await expect(
		changeCatalogMember(stock.id, { email: ' Bob@WILOPOCARGO.ID ', role: currentRole }, role, signal)
	).resolves.toEqual({ status: 'updated' });
});

it.each([
	[400, 'invalid_request'],
	[409, 'member_stale'],
	[409, 'catalog_conflict'],
	[422, 'viewer_limit'],
	[422, 'editor_limit'],
	[422, 'exclusion_limit']
])('preserves member change error %s %s for recovery', async (status, detail) => {
	vi.stubGlobal('fetch', async () => Response.json({ detail }, { status }));
	await expect(
		changeCatalogMember(
			stock.id,
			{ email: 'bob@wilopocargo.id', role: 'viewer' },
			'revoked',
			new AbortController().signal
		)
	).rejects.toMatchObject({ status, detail });
});

it('keeps the HTTP status when a catalog error has no JSON body', async () => {
	vi.stubGlobal('fetch', async () => new Response(null, { status: 503 }));
	await expect(catalogMembers(stock.id, new AbortController().signal)).rejects.toMatchObject({
		status: 503
	});
});
