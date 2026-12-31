import type { Readable } from 'svelte/store';
import type { WiloAction, WiloBrief, WiloToolkit } from '$lib/apis/chats';

export type Banner = {
	i18n?: Record<string, { content: string }>;
	id: string;
	type: string;
	title?: string;
	content: string;
	url?: string;
	dismissible?: boolean;
	timestamp: number;
};

export enum TTS_RESPONSE_SPLIT {
	PUNCTUATION = 'punctuation',
	PARAGRAPHS = 'paragraphs',
	NONE = 'none'
}

export type MachineContext = {
	machineId: string | null;
	currentDirectory: string;
	file?: import('$lib/apis/machines').FilesystemFile | null;
};

export type AppLayoutContext = {
	openPageTab?: (tab: { href: string; label: string; inSplit?: boolean }) => void;
	openProfile?: (userId: string) => void;
	initNewChat?: (options?: {
		preserveTabs?: boolean;
		preserveInput?: boolean;
		temporary?: boolean;
		url?: URL;
	}) => Promise<void>;
};

export type ComposerToolApproval = {
	chatId: string;
	messageId: string;
	callId: string;
	name: string;
	arguments?: unknown;
	/** Only this person can allow it, after seeing all of it. */
	explicit: boolean;
	resolve: (approved: boolean) => Promise<void>;
};

/** State of the chat a component is rendered in, so a side chat doesn't read the main chat's. */
export type ChatContext = {
	chatId: typeof import('$lib/stores').chatId;
	models: typeof import('$lib/stores').models;
	isWilo: Readable<boolean>;
	/** What Wilo's own chat is called. Empty in other chats, also in a thread that Wilo works on. */
	wiloTitle: Readable<string>;
	wiloIntro: Readable<{
		actions: WiloAction[];
		pending: boolean;
		error: string;
		brief: WiloBrief;
	} | null>;
	connectWilo?: (toolkit: WiloToolkit) => void;
	toggleWiloBrief?: () => void;
	temporary: typeof import('$lib/stores').temporaryChat;
	audioQueue: typeof import('$lib/stores').audioQueue;
	composerToolApproval?: Readable<ComposerToolApproval | null>;
	submitPrompt?: (prompt: string) => void;
	/** The folder the chat's file panel shows on a machine, if it shows one there. */
	getCurrentDirectory?: (machineId: string | null) => string | undefined;
};

export type WorkspaceContext = {
	workspaceCounts: import('svelte/store').Writable<
		Record<import('$lib/stores').WorkspaceSection, number | null>
	>;
};
