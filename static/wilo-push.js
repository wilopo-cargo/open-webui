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

// A new tab each time. A worker cannot see which chat an open one shows, only the address it was opened with.
self.addEventListener('notificationclick', (event) => {
	event.notification.close();
	event.waitUntil(self.clients.openWindow(chat));
});
