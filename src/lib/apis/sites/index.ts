import { WEBUI_API_BASE_URL } from '$lib/constants';

export type CatalogScope = 'all' | 'owned';
export type CatalogEntry = { id: string; title: string; hidden?: boolean };
type CatalogPage = { items: CatalogEntry[]; next: string | null };

export type RequestedRole = 'viewer' | 'editor';
export type AppRole = RequestedRole | 'owner';
export type CatalogGrant = { id: string; role: AppRole; url: string };
export type CatalogMember = { email: string; role: RequestedRole } | { email: string; role: 'revoked' };
export type CatalogMembers = { owner: string; company_wide: boolean; members: CatalogMember[] };
export type CatalogDetails = {
	status: 'allowed';
	url: string;
	role: AppRole;
	owner: string;
	pending_role: 'editor' | null;
};
export type CatalogAccess =
	| CatalogDetails
	| { status: 'restricted' }
	| { status: 'pending'; pending_role: RequestedRole };

export class CatalogRequestError extends Error {
	constructor(
		readonly status: number,
		readonly detail?: string
	) {
		super('App Catalog request failed');
	}
}

async function catalogRequest<T>(
	path: string,
	signal: AbortSignal,
	body?:
		| { confirmation: true; role: RequestedRole }
		| { hidden: boolean }
		| { ids: string[] }
		| { email: string; current_role: RequestedRole; role: CatalogMember['role']; confirmation: true }
): Promise<T> {
	const response = await fetch(`${WEBUI_API_BASE_URL}/sites/catalog${path}`, {
		method: body ? 'POST' : 'GET',
		headers: {
			Authorization: `Bearer ${localStorage.token}`,
			Accept: 'application/json',
			...(body && { 'Content-Type': 'application/json' })
		},
		body: body && JSON.stringify(body),
		signal
	});
	if (!response.ok) {
		const payload = await response.json().catch(() => null);
		throw new CatalogRequestError(
			response.status,
			typeof payload?.detail === 'string' ? payload.detail : undefined
		);
	}
	return response.json();
}

export async function listCatalog(scope: CatalogScope, signal: AbortSignal): Promise<CatalogEntry[]> {
	const items: CatalogEntry[] = [];
	let after: string | null = null;
	do {
		const page: CatalogPage = await catalogRequest(
			`?scope=${encodeURIComponent(scope)}${after ? `&after=${encodeURIComponent(after)}` : ''}`,
			signal
		);
		items.push(...page.items);
		after = page.next;
	} while (after);
	return items;
}

export const openCatalogApp = (id: string, signal: AbortSignal) =>
	catalogRequest<CatalogAccess>(`/${encodeURIComponent(id)}/open`, signal);

export async function catalogGrants(ids: string[], signal: AbortSignal): Promise<CatalogGrant[]> {
	const { items } = await catalogRequest<{ items: CatalogGrant[] }>('/access', signal, { ids });
	return items;
}

export const catalogDetails = (id: string, signal: AbortSignal) =>
	catalogRequest<CatalogDetails>(`/${encodeURIComponent(id)}/details`, signal);

export const catalogMembers = (id: string, signal: AbortSignal) =>
	catalogRequest<CatalogMembers>(`/${encodeURIComponent(id)}/members`, signal);

export const changeCatalogMember = (
	id: string,
	member: Extract<CatalogMember, { role: RequestedRole }>,
	role: CatalogMember['role'],
	signal: AbortSignal
) =>
	catalogRequest<{ status: 'updated' }>(`/${encodeURIComponent(id)}/members`, signal, {
		email: member.email.trim().toLowerCase(),
		current_role: member.role,
		role,
		confirmation: true
	});

export const requestCatalogAccess = (id: string, role: RequestedRole, signal: AbortSignal) =>
	catalogRequest<Exclude<CatalogAccess, { status: 'restricted' }>>(
		`/${encodeURIComponent(id)}/request`,
		signal,
		{ confirmation: true, role }
	);

export const setCatalogVisibility = (id: string, hidden: boolean, signal: AbortSignal) =>
	catalogRequest<{ hidden: boolean }>(`/${encodeURIComponent(id)}/visibility`, signal, { hidden });

export function sortCatalog(items: CatalogEntry[], locale: string): CatalogEntry[] {
	const { compare } = new Intl.Collator(locale);
	return [...items].sort(
		(a, b) => compare(a.title, b.title) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0)
	);
}

export function searchCatalog(items: CatalogEntry[], query: string, locale: string): CatalogEntry[] {
	const search = query.trim().toLocaleLowerCase(locale);
	return search
		? items.filter((item) => item.title.toLocaleLowerCase(locale).includes(search))
		: items;
}
