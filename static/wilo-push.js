// Shows one fixed text: a push from Wilo is empty, so nothing about work passes through a push service.
const chat = `/c/${new URL(self.location.href).searchParams.get('chat')}`;

self.addEventListener('push', (event) => {
	event.waitUntil(
		self.registration.showNotification('Wilo', {
			body: 'Ada yang perlu kamu lihat sekarang.',
			icon: '/static/favicon.png',
			tag: 'wilo',
			renotify: true
		})
	);
});

self.addEventListener('notificationclick', (event) => {
	event.notification.close();
	event.waitUntil(
		self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windows) => {
			const open = windows.find((client) => new URL(client.url).pathname === chat);
			return open ? open.focus() : self.clients.openWindow(chat);
		})
	);
});
