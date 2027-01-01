import type { WiloToolkit } from '$lib/apis/chats';

const loopback = ['localhost', '127.0.0.1', '[::1]'];

export function allowed(toolkit: WiloToolkit, url: URL, page: URL) {
	if (url.username || url.password || url.hash || !url.searchParams.get('state')) return false;
	if (toolkit !== 'erp') {
		return url.origin === 'https://accounts.google.com' && url.pathname === '/o/oauth2/v2/auth';
	}
	// The server also checks the configured issuer, endpoint, scope and callback.
	if (url.pathname !== '/oauth/authorize') return false;
	if (url.protocol === 'https:') {
		return url.origin === 'https://core.wilopocargo.com' || url.origin === page.origin;
	}
	return url.protocol === 'http:' && loopback.includes(page.hostname) && loopback.includes(url.hostname);
}
