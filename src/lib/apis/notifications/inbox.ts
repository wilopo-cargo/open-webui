import { WEBUI_API_BASE_URL } from '$lib/constants';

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

// t('Pending')
// t('Approved')
// t('Rejected')
// t('Revoked')
// t('No longer pending')
export const datasetStatusLabels: Record<DatasetAccessStatus, string> = {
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
	...datasetInboxLabels
};
