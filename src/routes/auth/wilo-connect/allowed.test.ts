import { describe, expect, it } from 'vitest';
import { allowed } from './allowed';

const app = new URL('https://192.168.1.7:8443/auth/wilo-connect/erp');
const authorize = '/oauth/authorize?state=example';

describe('Wilo account handoff', () => {
	it('allows an ERP gateway on the same HTTPS origin, but not another LAN service', () => {
		expect(allowed('erp', new URL(authorize, app), app)).toBe(true);
		for (const origin of ['https://192.168.1.8:8443', 'https://192.168.1.7:8444', 'http://192.168.1.7:8443']) {
			expect(allowed('erp', new URL(authorize, origin), app)).toBe(false);
		}
		const insecure = new URL('http://192.168.1.7:8443');
		expect(allowed('erp', new URL(authorize, insecure), insecure)).toBe(false);
	});

	it('checks the full authorization path, state and provider even on the same origin', () => {
		for (const path of ['/oauth/authorize', '/oauth/authorize?state=', '/elsewhere?state=x', `${authorize}#other`]) {
			expect(allowed('erp', new URL(path, app), app)).toBe(false);
		}
		const withCredentials = new URL(authorize, app);
		withCredentials.username = 'other';
		expect(allowed('erp', withCredentials, app)).toBe(false);
		expect(allowed('gmail', new URL(authorize, app), app)).toBe(false);
	});

	it('keeps the production endpoints and limits local HTTP to loopback on both ends', () => {
		const web = new URL('https://ai.wilopocargo.com');
		expect(allowed('erp', new URL(authorize, 'https://core.wilopocargo.com'), web)).toBe(true);
		expect(allowed('gmail', new URL('https://accounts.google.com/o/oauth2/v2/auth?state=x'), web)).toBe(true);
		const local = new URL(authorize, 'http://127.0.0.1:3302');
		expect(allowed('erp', local, new URL('http://localhost:3300'))).toBe(true);
		expect(allowed('erp', local, web)).toBe(false);
	});
});
