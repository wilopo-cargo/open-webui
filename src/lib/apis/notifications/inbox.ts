import { WEBUI_API_BASE_URL } from '$lib/constants';
import type { RequestedRole } from '$lib/apis/sites';

export type InboxItem = {
	id: string;
	event_type: string;
	actor_type: 'user' | 'system';
	actor: { id: string; name: string } | null;
	resource_type: string | null;
	resource_id: string | null;
	object_type: string | null;
	object_id: string | null;
	title: string;
	preview: string;
	data: {
		message?: string;
		message_id?: string;
		model_name?: string;
		parent_id?: string;
		start_at?: number;
		target_type?: string;
		target_id?: string;
	};
	created_at: string;
	seen_at: string | null;
	read_at: string | null;
	is_new?: boolean;
};

export type InboxPage = {
	items: InboxItem[];
	next_cursor: string | null;
	count?: number;
	acknowledged_count?: number;
	acknowledged_at?: string;
};

export type DatasetAccessDecision = 'approve' | 'reject';
type DatasetAccessStatus = 'pending' | 'approved' | 'rejected' | 'revoked' | 'stale';
type RecordScope = 'own' | 'all';
export type AppAccessDecision = 'approve' | 'reject';
type AppAccessRequestStatus = 'pending' | 'approved' | 'rejected' | 'stale';

// t('Dataset access requested')
// t('Dataset access approved')
// t('Dataset access rejected')
// t('Dataset access revoked')
const datasetInboxLabels = {
	'dataset.requested': 'Dataset access requested',
	'dataset.approved': 'Dataset access approved',
	'dataset.rejected': 'Dataset access rejected',
	'dataset.revoked': 'Dataset access revoked'
};

export type DatasetInboxItem = InboxItem & {
	event_type: keyof typeof datasetInboxLabels;
	data: {
		dataset_id: string;
		name: string;
		slug: string;
		revision: string;
		app_owner: string;
		permissions: {
			insert?: true;
			select?: RecordScope;
			update?: RecordScope;
			delete?: RecordScope;
		};
		viewers: string[];
		status: DatasetAccessStatus;
	};
};

export const isDatasetInboxItem = (item: InboxItem): item is DatasetInboxItem =>
	Object.hasOwn(datasetInboxLabels, item.event_type);

// t('App access requested')
// t('App access approved')
// t('App access rejected')
// t('App access changed')
// t('App access revoked')
const appAccessInboxLabels = {
	'app_access.requested': 'App access requested',
	'app_access.approved': 'App access approved',
	'app_access.rejected': 'App access rejected',
	'app_access.changed': 'App access changed',
	'app_access.revoked': 'App access revoked'
};

export type AppAccessInboxItem = InboxItem & {
	data: { title: string; revision: string; requested_role: RequestedRole };
} & (
		| {
				event_type: 'app_access.requested';
				data: { slug: string; requester: string; status: AppAccessRequestStatus };
		  }
		| { event_type: 'app_access.approved'; data: { slug: string; status: 'approved' } }
		| { event_type: 'app_access.rejected'; data: { status: 'rejected' } }
		| { event_type: 'app_access.changed'; data: { slug: string; status: 'changed' } }
		| { event_type: 'app_access.revoked'; data: { slug?: never; status: 'revoked' } }
	);

export const isAppAccessInboxItem = (item: InboxItem): item is AppAccessInboxItem =>
	Object.hasOwn(appAccessInboxLabels, item.event_type);

// t('Pending')
// t('Approved')
// t('Rejected')
// t('Revoked')
// t('No longer pending')
export const accessStatusLabels: Record<DatasetAccessStatus, string> = {
	pending: 'Pending',
	approved: 'Approved',
	rejected: 'Rejected',
	revoked: 'Revoked',
	stale: 'No longer pending'
};

class InboxRequestError extends Error {
	constructor(message: string, readonly status: number) {
		super(message);
	}
}

export async function inboxRequest<T>(path: string, method = 'GET'): Promise<T> {
	const response = await fetch(`${WEBUI_API_BASE_URL}/notifications/inbox${path}`, {
		method,
		headers: { Authorization: `Bearer ${localStorage.token}`, Accept: 'application/json' }
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({}));
		throw new InboxRequestError(error?.detail || 'Could not load inbox', response.status);
	}
	return response.json();
}

export async function decideInboxDataset(
	id: string,
	decision: DatasetAccessDecision
): Promise<'approved' | 'rejected' | 'stale'> {
	try {
		const { status } = await inboxRequest<{ status: string }>(
			`/${encodeURIComponent(id)}/dataset/${decision}`,
			'POST'
		);
		if (status === 'approved' || status === 'rejected') return status;
		throw new Error('Unexpected dataset decision status');
	} catch (error) {
		if (error instanceof InboxRequestError && error.status === 409) return 'stale';
		throw error;
	}
}

export async function decideInboxAppAccess(
	id: string,
	decision: AppAccessDecision
): Promise<'approved' | 'rejected' | 'stale' | 'viewer_limit' | 'editor_limit'> {
	try {
		const { status } = await inboxRequest<{ status: string }>(
			`/${encodeURIComponent(id)}/app-access/${decision}`,
			'POST'
		);
		if (status === 'approved' || status === 'rejected') return status;
		throw new Error('Unexpected app access decision status');
	} catch (error) {
		if (error instanceof InboxRequestError) {
			if (error.status === 409 && error.message === 'request_stale') return 'stale';
			if (error.status === 422 && (error.message === 'viewer_limit' || error.message === 'editor_limit'))
				return error.message;
		}
		throw error;
	}
}

// Preserve dynamically translated labels for i18n extraction.
// t('{{name}} commented')
// t('{{name}} replied')
// t('{{name}} mentioned you')
// t('{{modelName}} mentioned you')
// t('Upcoming event')
// t('Automation failed')
// t('{{name}} assigned you a task')
// t('Announcement')
export const inboxLabels: Record<string, string> = {
	'comment.created': '{{name}} commented',
	'comment.replied': '{{name}} replied',
	'comment.mentioned': '{{name}} mentioned you',
	'channel.mentioned': '{{name}} mentioned you',
	'chat.mentioned': '{{modelName}} mentioned you',
	'channel.replied': '{{name}} replied',
	'calendar.alert_triggered': 'Upcoming event',
	'automation.run_failed': 'Automation failed',
	'task.assigned': '{{name}} assigned you a task',
	'system.announcement': 'Announcement',
	...datasetInboxLabels,
	...appAccessInboxLabels
};
