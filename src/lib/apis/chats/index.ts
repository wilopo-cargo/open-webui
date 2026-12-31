import { WEBUI_API_BASE_URL } from '$lib/constants';
import { getTimeRange } from '$lib/utils';

const getErrorDetail = (err: any) => {
	if (Array.isArray(err?.detail)) {
		return err.detail.map((e: { msg?: string }) => e.msg || JSON.stringify(e)).join(', ');
	}

	return err?.detail ?? err;
};

export const getChatConfig = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/config`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const updateChatConfig = async (token: string, config: object) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/config`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify(config)
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const WILO_TOOLKITS = {
	gmail: 'Gmail',
	googlecalendar: 'Google Calendar',
	googlesheets: 'Google Sheets',
	erp: 'ERP'
};
export type WiloToolkit = keyof typeof WILO_TOOLKITS;
export type WiloAction = { toolkit: WiloToolkit; action: 'connect' | 'reconnect' };
export type WiloBrief = 'new' | 'enabled' | 'paused';
type WiloStatus = { wilo_brief: WiloBrief; actions: WiloAction[] };
export type WiloFollowUp = { id: string; text: string; done: boolean };
export type WiloRequest = {
	id: string;
	title: string;
	person: string;
	since: number;
	done_at: number | null;
	url: string;
	due: string | null;
	late: boolean;
};
export type WiloScore = { on_time: number; late: number; unknown: number; excluded: number };
type WiloPromise = {
	team: string;
	due_days: number;
	goal: number;
	period: 'week' | 'month';
	helps: string | null; // The company target it helps.
};
export type WiloTarget = WiloPromise & {
	now: WiloScore;
	before: (WiloScore & WiloPromise) | null;
	next: { starts_on: string; goal: null } | ({ starts_on: string } & WiloPromise) | null;
};
// A target for a number in V3 or a sheet. The texts are ready to show, because the brief uses the same ones.
export type WiloNumber = {
	id: string;
	name: string;
	team: string;
	company: boolean;
	goal: string;
	now: string | null;
	reached: boolean | null;
	before: string | null;
	from: string;
	url: string | null;
	partial: boolean; // V3 counted only the customers assigned to the person who set it.
	set_by: string;
	read_at: number | null;
	problem: string | null;
	starts_on: string | null; // Set while it still has to start.
	ends_on: string | null;
	helps: string | null; // The company target it helps.
	helped_by: string[];
	waiting: boolean; // A proposal for the company.
	may_confirm: boolean;
};
export type WiloTeam = {
	id: string;
	name: string;
	target: WiloTarget | null;
	people: {
		id: string;
		name: string;
		checked_at: number | null;
		open: number;
		score: WiloScore | null;
	}[];
	late: WiloCase[]; // Past the deadline and still open.
	settled: WiloCase[]; // Finished too late, or taken out of the score. This period and the one before.
};
// Work from another place in V3, such as overdue invoices. The texts are ready to show.
export type WiloWork = {
	id: string;
	title: string;
	note: string;
	url: string;
	verdict: 'right' | 'wrong' | null; // What this person said about it.
};
export type WiloSource = {
	source: string;
	title: string;
	testing: boolean; // Only the people who test it see it.
	count: number;
	rows: WiloWork[];
};
// What a browser needs for notifications, and the ones of this person that have them.
export type WiloQuestion = {
	id: string;
	text: string;
	mine: boolean;
	person: string; // Who has to answer it, or who asked.
	asked_at: number;
	answer: string | null;
	answered_at: number | null;
};
export type WiloApproved = {
	id: string;
	title: string;
	status: 'done' | 'refused' | 'unknown';
	at: number;
	asked: boolean; // False when a rule allowed it.
};
export type WiloRules = {
	rules: { tool: string; title: string; daily_max: number; until: string; used: number }[];
	offers: { tool: string; title: string; times: number }[]; // What they approved often enough to stop asking.
};
export type WiloPush = { key: string; devices: string[]; chat: string };
type WiloExclusion = { excluded_by: string | null; why: string | null };
export type WiloCase = WiloExclusion & {
	id: string;
	title: string;
	person: string;
	due: string;
	url: string;
	done: boolean;
	may_exclude: boolean;
};
export type WiloBlocker = {
	id: string;
	item_id: string | null;
	reason: string;
	asked: boolean; // A division head asks another division. The others go to someone's own leader.
	text: string;
	title: string | null;
	url: string | null;
	mine: boolean;
	author: string;
	shared_at: number;
	status: 'shared' | 'confirmed' | 'rejected' | 'resolved';
	open: boolean;
	late: boolean; // One working day passed without an answer.
	waits_for: string;
	answered_by: string | null;
	why: string | null;
	may_answer: boolean;
};
export type WiloBlockers = {
	reasons: Record<string, string>;
	audience: string | null; // Who will read what this person shares. Null when nobody can.
	divisions: { id: string; name: string; audience: string }[]; // Which ones this person may ask for help.
	rows: WiloBlocker[];
};
export type WiloDraft = {
	id: string;
	text: string;
	reason: string | null; // Set when it is a blocker and not a tip.
	created_at: number;
};
export type WiloTip = {
	id: string;
	text: string;
	author: string;
	mine: boolean;
	team: string;
	shared_at: number;
	checked_by: string | null;
	wrong_by: string | null; // Wilo does not use it until it is corrected.
	wrong_why: string | null;
	may_check: boolean;
	may_change: boolean;
};
export type WiloTips = {
	audience: string | null; // Who will read what this person shares. Null when Wilo cannot tell.
	drafts: WiloDraft[];
	solved: string[]; // Their ended blockers that have no tip yet.
	total: number; // How many this person can read. The newest are in the list.
	tips: WiloTip[];
	// For the leaders of a division: which other teams read its tips too.
	open_to: { id: string; name: string; teams: { id: string; name: string; reads: boolean }[] }[];
};
export type WiloKnownTip = { id: string; text: string; author: string; date: string };
type WiloTipShare = {
	text: string;
	audience: string;
	draft_id?: string;
	blocker_id?: string;
	reason?: string;
};
type WiloTipChange = {
	change: 'right' | 'wrong' | 'edit' | 'remove';
	seen: string;
	seen_why: string | null;
	text?: string;
};
export type WiloShared = Pick<WiloActivity, 'blockers' | 'tips'>;
type WiloBlockerShare = { text: string; audience: string } & (
	| { item_id: string; reason: string }
	| { to_team: string }
);
type WiloBlockerAnswer = { answer: 'confirmed' | 'rejected' | 'resolved'; why?: string };
export type WiloActivity = {
	requests: {
		signed_in: boolean;
		listed: boolean; // False hides the saved titles until the next check.
		checked_at: number | null;
		since: number | null;
		open: WiloRequest[];
		done_this_week: number;
		made: WiloRequest[];
		target: WiloTarget | null;
		cases: (WiloRequest & WiloExclusion & { state: 'on_time' | 'late' | 'unknown' | 'excluded' })[];
		sources: WiloSource[];
	} | null;
	teams?: WiloTeam[]; // Only when asked for.
	numbers?: WiloNumber[]; // Comes with the teams.
	blockers?: WiloBlockers | null; // Comes with the teams. Null while switched off.
	tips?: WiloTips | null; // The same.
	push?: WiloPush | null; // The same. Null while nothing urgent is switched on for this person.
	alerts?: boolean; // Comes with the teams. Whether Wilo speaks up about new email during the day.
	actions?: WiloApproved[]; // Comes with the teams. What they approved in V3 lately.
	rules?: WiloRules | null; // Comes with the teams. Null while switched off.
	questions?: WiloQuestion[] | null; // The same.
	items: WiloFollowUp[];
	last_at: number | null;
	result: 'posted' | 'unavailable' | 'partial' | null;
	running: boolean;
	next_at: number | null;
};
export type WiloActivityUpdate =
	| { text: string }
	| { id: string; done: boolean }
	| { remove: string };

async function wiloRequest<T>(
	token: string,
	path: string,
	method: 'GET' | 'POST',
	body?:
		| { enabled: boolean }
		| { why: string | null }
		| WiloActivityUpdate
		| WiloBlockerShare
		| WiloBlockerAnswer
		| WiloTipShare
		| WiloTipChange
		| { text: string }
		| { answer: string | null }
		| { tool: string; daily_max: number | null; days?: number }
		| { verdict: 'right' | 'wrong'; why: string }
		| { endpoint: string; on: boolean }
		| { team_id: string; reader: string; reads: boolean },
	signal?: AbortSignal
): Promise<T> {
	const response = await fetch(`${WEBUI_API_BASE_URL}/chats/wilo/${path}`, {
		method,
		headers: { authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
		body: JSON.stringify(body),
		cache: 'no-store',
		signal
	});
	if (!response.ok) {
		const detail = (await response.json().catch(() => null))?.detail;
		throw new Error(typeof detail === 'string' ? detail : 'Wilo unavailable', {
			cause: response.status
		});
	}
	return response.json();
}

export const startWilo = (token: string) => wiloRequest<WiloStatus>(token, 'start', 'POST');
export const getWiloConnections = (token: string) =>
	wiloRequest<WiloStatus>(token, 'connections', 'GET');
export const connectWilo = (token: string, toolkit: WiloToolkit) =>
	wiloRequest<{ redirect_url: string }>(token, `connect/${toolkit}`, 'POST');
export const setWiloBrief = (token: string, enabled: boolean) =>
	wiloRequest<{ wilo_brief: WiloBrief }>(token, 'brief', 'POST', { enabled });
export const getWiloActivity = (token: string, signal: AbortSignal, teams: boolean) =>
	wiloRequest<WiloActivity>(token, `activity?teams=${teams}`, 'GET', undefined, signal);
export const updateWiloActivity = (
	token: string,
	update: WiloActivityUpdate,
	signal: AbortSignal
) => wiloRequest<Omit<WiloActivity, 'requests' | 'teams'>>(token, 'activity', 'POST', update, signal);

export const shareWiloBlocker = (token: string, blocker: WiloBlockerShare) =>
	wiloRequest<WiloShared>(token, 'blockers', 'POST', blocker, AbortSignal.timeout(10000));
export const answerWiloBlocker = (token: string, id: string, answer: WiloBlockerAnswer) =>
	wiloRequest<WiloShared>(
		token,
		`blockers/${encodeURIComponent(id)}`,
		'POST',
		answer,
		AbortSignal.timeout(10000)
	);

export const shareWiloTip = (token: string, tip: WiloTipShare) =>
	wiloRequest<WiloShared>(token, 'tips', 'POST', tip, AbortSignal.timeout(10000));
export const getKnownWiloTips = (token: string, text: string) =>
	wiloRequest<WiloKnownTip[]>(token, 'tips/known', 'POST', { text }, AbortSignal.timeout(10000));
export const findWiloTips = (token: string, find: string) =>
	wiloRequest<WiloTips | null>(
		token,
		`tips?find=${encodeURIComponent(find)}`,
		'GET',
		undefined,
		AbortSignal.timeout(10000)
	);
export const setWiloTipReader = (token: string, team_id: string, reader: string, reads: boolean) =>
	wiloRequest<WiloShared>(
		token,
		'tips/readers',
		'POST',
		{ team_id, reader, reads },
		AbortSignal.timeout(10000)
	);
export const changeWiloTip = (token: string, id: string, change: WiloTipChange) =>
	wiloRequest<WiloShared>(
		token,
		`tips/${encodeURIComponent(id)}`,
		'POST',
		change,
		AbortSignal.timeout(10000)
	);

export const setWiloDevice = (token: string, endpoint: string, on: boolean) =>
	wiloRequest<{ push: WiloPush | null }>(token, 'devices', 'POST', { endpoint, on }, AbortSignal.timeout(10000));

export const judgeWiloWork = (
	token: string,
	id: string,
	verdict: 'right' | 'wrong',
	why: string
) =>
	wiloRequest<Pick<WiloActivity, 'requests'>>(
		token,
		`items/${encodeURIComponent(id)}`,
		'POST',
		{ verdict, why },
		AbortSignal.timeout(10000)
	);

/** Let Wilo do one kind of action without asking. Without a daily maximum it asks again. */
export const setWiloRule = (token: string, tool: string, daily_max: number | null, days?: number) =>
	wiloRequest<Pick<WiloActivity, 'rules'>>(
		token,
		'rules',
		'POST',
		{ tool, daily_max, days },
		AbortSignal.timeout(10000)
	);

/** Answer a colleague, or take back your own question by answering null. */
export const answerWiloQuestion = (token: string, id: string, answer: string | null) =>
	wiloRequest<Pick<WiloActivity, 'questions'>>(
		token,
		`questions/${encodeURIComponent(id)}`,
		'POST',
		{ answer },
		AbortSignal.timeout(10000)
	);

export const answerWiloProposal = (token: string, id: string, answer: 'confirmed' | 'rejected') =>
	wiloRequest<Pick<WiloActivity, 'numbers'>>(
		token,
		`numbers/${encodeURIComponent(id)}`,
		'POST',
		{ answer },
		AbortSignal.timeout(10000)
	);

// Takes a late request out of the score. Without a reason it counts again.
export const excludeWiloCase = (token: string, id: string, why: string | null) =>
	wiloRequest<WiloTeam[]>(
		token,
		`cases/${encodeURIComponent(id)}`,
		'POST',
		{ why },
		AbortSignal.timeout(10000)
	);

export type WiloThread = {
	title: string;
	status: 'running' | 'waiting' | 'done' | 'stopped' | 'failed';
	result: string; // How the answer starts. Empty until it is done.
};

/** The job that Wilo handed to a thread after this message. */
export const getWiloThread = (token: string, id: string, after: string) =>
	wiloRequest<WiloThread>(
		token,
		`threads/${id}?after=${encodeURIComponent(after)}`,
		'GET',
		undefined,
		AbortSignal.timeout(10000)
	);

export const createWiloChat = async (token: string): Promise<{ id: string }> => {
	const response = await fetch(`${WEBUI_API_BASE_URL}/chats/wilo`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			authorization: `Bearer ${token}`
		}
	});

	const result = await response.json();
	if (!response.ok) throw getErrorDetail(result);
	if (typeof result?.id !== 'string' || !result.id) throw new Error('Invalid Wilo chat response');

	return result;
};

export const createNewChat = async (
	token: string,
	chat: object,
	folderId: string | null,
	variables: object | null = null,
	// The task the chat is started from; it must be in the same folder.
	taskId: string | null = null
) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/new`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			authorization: `Bearer ${token}`
		},
		body: JSON.stringify({
			chat: chat,
			...(variables !== null ? { variables } : {}),
			folder_id: folderId ?? null,
			...(taskId ? { task_id: taskId } : {})
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const unarchiveAllChats = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/unarchive/all`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err.detail;

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const unshareAllChats = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/share/all`, {
		method: 'DELETE',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err.detail;

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const importChats = async (token: string, chats: object[]) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/import`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			authorization: `Bearer ${token}`
		},
		body: JSON.stringify({
			chats
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getChatList = async (
	token: string = '',
	page: number | null = null,
	include_pinned: boolean = false,
	include_folders: boolean = false,
	view: {
		sortBy?: 'updated_at' | 'created_at';
		status?: 'active' | 'archived' | 'all';
		limit?: number;
	} = {}
) => {
	let error = null;
	const searchParams = new URLSearchParams();

	if (page !== null) {
		searchParams.append('page', `${page}`);
	}

	if (view.limit) {
		searchParams.append('limit', `${view.limit}`);
	}

	if (view.sortBy) {
		searchParams.append('sort_by', view.sortBy);
	}

	if (view.status) {
		searchParams.append('status', view.status);
	}

	if (include_folders) {
		searchParams.append('include_folders', 'true');
	}

	if (include_pinned) {
		searchParams.append('include_pinned', 'true');
	}

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/?${searchParams.toString()}`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	if (!res) {
		return [];
	}

	// Date headings follow the date the list is sorted by.
	return res.map((chat) => ({
		...chat,
		time_range: getTimeRange(view.sortBy === 'created_at' ? chat.created_at : chat.updated_at)
	}));
};

export const getChatListByUserId = async (
	token: string = '',
	userId: string,
	page: number = 1,
	filter?: object
) => {
	let error = null;

	const searchParams = new URLSearchParams();

	searchParams.append('page', `${page}`);

	if (filter) {
		Object.entries(filter).forEach(([key, value]) => {
			if (value !== undefined && value !== null) {
				searchParams.append(key, value.toString());
			}
		});
	}

	const res = await fetch(
		`${WEBUI_API_BASE_URL}/chats/list/user/${userId}?${searchParams.toString()}`,
		{
			method: 'GET',
			headers: {
				Accept: 'application/json',
				'Content-Type': 'application/json',
				...(token && { authorization: `Bearer ${token}` })
			}
		}
	)
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res.map((chat) => ({
		...chat,
		time_range: getTimeRange(chat.updated_at)
	}));
};

export const getArchivedChatList = async (
	token: string = '',
	page: number = 1,
	filter?: object,
	signal?: AbortSignal
) => {
	let error = null;

	const searchParams = new URLSearchParams();
	searchParams.append('page', `${page}`);

	if (filter) {
		Object.entries(filter).forEach(([key, value]) => {
			if (value !== undefined && value !== null) {
				searchParams.append(key, value.toString());
			}
		});
	}

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/archived?${searchParams.toString()}`, {
		method: 'GET',
		signal,
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			if (signal?.aborted) return null;
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (signal?.aborted) return null;

	if (error) {
		throw error;
	}

	return res.map((chat) => ({
		...chat,
		time_range: getTimeRange(chat.updated_at)
	}));
};

export const getArchivedChatCount = async (token: string = '') => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/archived/count`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getSharedChatList = async (
	token: string = '',
	page: number = 1,
	filter?: object,
	signal?: AbortSignal
) => {
	let error = null;

	const searchParams = new URLSearchParams();
	searchParams.append('page', `${page}`);

	if (filter) {
		Object.entries(filter).forEach(([key, value]) => {
			if (value !== undefined && value !== null) {
				searchParams.append(key, value.toString());
			}
		});
	}

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/shared?${searchParams.toString()}`, {
		method: 'GET',
		signal,
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			if (signal?.aborted) return null;
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (signal?.aborted) return null;

	if (error) {
		throw error;
	}

	return res.map((chat) => ({
		...chat,
		time_range: getTimeRange(chat.updated_at)
	}));
};

export const getAllChats = async (token: string) => {
	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/all`, {
		method: 'GET',
		headers: {
			Accept: 'application/x-ndjson',
			...(token && { authorization: `Bearer ${token}` })
		}
	});

	if (!res.ok) {
		const err = await res.json();
		console.error(err);
		throw err;
	}

	const reader = res.body?.getReader();
	if (!reader) {
		throw new Error('Response body is not readable');
	}

	const decoder = new TextDecoder();
	const chats: object[] = [];
	let buffer = '';

	while (true) {
		const { done, value } = await reader.read();
		if (done) break;

		buffer += decoder.decode(value, { stream: true });
		const lines = buffer.split('\n');
		// Keep the last potentially incomplete line in the buffer
		buffer = lines.pop() ?? '';

		for (const line of lines) {
			const trimmed = line.trim();
			if (trimmed) {
				chats.push(JSON.parse(trimmed));
			}
		}
	}

	// Process any remaining data in the buffer
	const remaining = buffer.trim();
	if (remaining) {
		chats.push(JSON.parse(remaining));
	}

	return chats;
};

export const getChatSearchSnippet = async (token: string, id: string, text: string) => {
	const searchParams = new URLSearchParams({ text });
	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/search/snippet?${searchParams}`, {
		headers: {
			Accept: 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	});
	if (!res.ok) throw getErrorDetail(await res.json());
	return (await res.json()) as string | null;
};

export const getChatListBySearchText = async (token: string, text: string, page: number = 1) => {
	let error = null;

	const searchParams = new URLSearchParams();
	searchParams.append('text', text);
	searchParams.append('page', `${page}`);

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/search?${searchParams.toString()}`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res.map((chat) => ({
		...chat,
		time_range: getTimeRange(chat.updated_at)
	}));
};

export const getChatsByFolderId = async (token: string, folderId: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/folder/${folderId}`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getChatListByFolderId = async (token: string, folderId: string, page: number = 1) => {
	let error = null;

	const searchParams = new URLSearchParams();
	if (page !== null) {
		searchParams.append('page', `${page}`);
	}

	const res = await fetch(
		`${WEBUI_API_BASE_URL}/chats/folder/${folderId}/list?${searchParams.toString()}`,
		{
			method: 'GET',
			headers: {
				Accept: 'application/json',
				'Content-Type': 'application/json',
				...(token && { authorization: `Bearer ${token}` })
			}
		}
	)
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getAllArchivedChats = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/all/archived`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getAllUserChats = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/all/db`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getAllTags = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/all/tags`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getPinnedChatList = async (token: string = '') => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/pinned`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res.map((chat) => ({
		...chat,
		time_range: getTimeRange(chat.updated_at)
	}));
};

export const getChatListByTagName = async (token: string = '', tagName: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/tags`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			name: tagName
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res.map((chat) => ({
		...chat,
		time_range: getTimeRange(chat.updated_at)
	}));
};

export const getChatById = async (token: string, id: string, signal?: AbortSignal) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}`, {
		signal,
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			if (signal?.aborted) return null;
			error = err.detail;

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export type ChatTokenCounts = {
	input_tokens: number | null;
	output_tokens: number | null;
	total_tokens: number | null;
	cached_tokens: number | null;
};

export type ChatTokenUsage = ChatTokenCounts & {
	partial: boolean;
	legacy: boolean;
	rows: (ChatTokenCounts & {
		source: 'main' | 'subagent' | 'task';
		model_id: string | null;
		partial: boolean;
	})[];
};

export const getChatTokenUsage = async (
	token: string,
	id: string,
	signal?: AbortSignal
): Promise<ChatTokenUsage> => {
	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${encodeURIComponent(id)}/token-usage`, {
		cache: 'no-store',
		signal,
		headers: {
			Accept: 'application/json',
			authorization: `Bearer ${token}`
		}
	});
	if (!res.ok) throw getErrorDetail(await res.json());
	return res.json();
};

export const getChatByShareId = async (token: string, share_id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/share/${share_id}`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getChatPinnedStatusById = async (token: string, id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/pinned`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err;

			if ('detail' in err) {
				error = err.detail;
			} else {
				error = err;
			}

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const toggleChatPinnedStatusById = async (token: string, id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/pin`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err;

			if ('detail' in err) {
				error = err.detail;
			} else {
				error = err;
			}

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const markChatUnreadById = async (token: string, id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/unread`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = 'detail' in err ? err.detail : err;
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const markChatsRead = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/read`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = 'detail' in err ? err.detail : err;
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const cloneChatById = async (token: string, id: string, title?: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/clone`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			...(title && { title: title })
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err;

			if ('detail' in err) {
				error = err.detail;
			} else {
				error = err;
			}

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const forkChatById = async (token: string, id: string, messageId?: string | null) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/fork`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			message_id: messageId ?? null
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err;

			if ('detail' in err) {
				error = err.detail;
			} else {
				error = err;
			}

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const cloneSharedChatById = async (token: string, id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/clone/shared`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err;

			if ('detail' in err) {
				error = err.detail;
			} else {
				error = err;
			}

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const shareChatById = async (token: string, id: string, shareMode?: 'continue' | null) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/share`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({ share_mode: shareMode })
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const updateChatFolderIdById = async (token: string, id: string, folderId?: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/folder`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			folder_id: folderId
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const archiveChatById = async (token: string, id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/archive`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const deleteSharedChatById = async (token: string, id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/share`, {
		method: 'DELETE',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const updateChatAccessGrants = async (
	token: string,
	id: string,
	accessGrants: object[],
	shareMode?: 'continue' | null
) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/shared/${id}/access/update`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			access_grants: accessGrants,
			share_mode: shareMode
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getChatAccessGrants = async (token: string, id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/shared/${id}/access`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const updateChatById = async (
	token: string,
	id: string,
	chat: object,
	variables: object | null = null
) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			chat: chat,
			...(variables !== null ? { variables } : {})
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const updateChatParams = async (
	token: string,
	id: string,
	params: Record<string, unknown>
) => {
	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/params`, {
		method: 'PATCH',
		headers: {
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify(params)
	});
	if (!res.ok) throw getErrorDetail(await res.json());
	return res.json();
};

export const addChatMessagesById = async (
	token: string,
	id: string,
	messages: Record<string, unknown>
) => {
	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/messages`, {
		method: 'POST',
		headers: {
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({ messages })
	});
	if (!res.ok) throw getErrorDetail(await res.json());
	return res.json();
};

export const compactChatById = async (token: string, id: string, model?: string | null) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/compact`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({ model })
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const deleteChatMessageById = async (token: string, id: string, messageId: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/messages/${messageId}`, {
		method: 'DELETE',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const resolveChatMessageToolCall = async (
	token: string,
	id: string,
	messageId: string,
	callId: string,
	action: 'approve' | 'reject' | 'answer',
	options: { answers?: unknown; timed_out?: boolean; title?: string; arguments?: unknown } = {}
) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/messages/${messageId}/resolve`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			call_id: callId,
			action,
			...options
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export type ChatChild = {
	id: string;
	title: string;
	type: 'subagent' | 'timer';
	status: 'waiting' | 'running' | 'scheduled' | 'done';
	created_at: number;
	due_at: number | null;
};

export const getChatChildren = async (token: string, id: string): Promise<ChatChild[]> => {
	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/children`, {
		headers: {
			Accept: 'application/json',
			authorization: `Bearer ${token}`
		}
	});
	if (!res.ok) throw getErrorDetail(await res.json());
	return res.json();
};

export const deleteChatById = async (token: string, id: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}`, {
		method: 'DELETE',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err.detail;

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const getTagsById = async (token: string, id: string, signal?: AbortSignal) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/tags`, {
		signal,
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			if (signal?.aborted) return null;
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const addTagById = async (token: string, id: string, tagName: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/tags`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			name: tagName
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err.detail;
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const updateTagColorById = async (
	token: string,
	id: string,
	tagName: string,
	color: string
) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/tags`, {
		method: 'PATCH',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			name: tagName,
			color
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const deleteTagById = async (token: string, id: string, tagName: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/${id}/tags`, {
		method: 'DELETE',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		},
		body: JSON.stringify({
			name: tagName
		})
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const deleteAllChats = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/`, {
		method: 'DELETE',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err.detail;

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const archiveAllChats = async (token: string) => {
	let error = null;

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/archive/all`, {
		method: 'POST',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = err.detail;

			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};
export const exportChatStats = async (token: string, page: number = 1, params: object = {}) => {
	let error = null;

	const searchParams = new URLSearchParams();
	searchParams.append('page', `${page}`);

	if (params) {
		for (const [key, value] of Object.entries(params)) {
			searchParams.append(key, `${value}`);
		}
	}

	const res = await fetch(`${WEBUI_API_BASE_URL}/chats/stats/export?${searchParams.toString()}`, {
		method: 'GET',
		headers: {
			Accept: 'application/json',
			'Content-Type': 'application/json',
			...(token && { authorization: `Bearer ${token}` })
		}
	})
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const exportSingleChatStats = async (token: string, chatId: string) => {
	let error = null;

	const res = await fetch(
		`${WEBUI_API_BASE_URL}/chats/stats/export/${encodeURIComponent(chatId)}`,
		{
			method: 'GET',
			headers: {
				Accept: 'application/json',
				'Content-Type': 'application/json',
				...(token && { authorization: `Bearer ${token}` })
			}
		}
	)
		.then(async (res) => {
			if (!res.ok) throw await res.json();
			return res.json();
		})
		.then((json) => {
			return json;
		})
		.catch((err) => {
			error = getErrorDetail(err);
			console.error(err);
			return null;
		});

	if (error) {
		throw error;
	}

	return res;
};

export const downloadChatStats = async (
	token: string = '',
	updated_at: number | null = null
): Promise<[Response | null, AbortController]> => {
	const controller = new AbortController();
	let error = null;

	let url = `${WEBUI_API_BASE_URL}/chats/stats/export?stream=true`;
	if (updated_at) url += `&updated_at=${updated_at}`;

	const res = await fetch(url, {
		signal: controller.signal,
		method: 'GET',
		headers: {
			'Content-Type': 'application/json',
			Authorization: `Bearer ${token}`
		}
	}).catch((err) => {
		console.error(err);
		error = getErrorDetail(err);
		return null;
	});

	if (error) {
		throw error;
	}

	return [res, controller];
};
