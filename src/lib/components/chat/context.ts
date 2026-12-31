import { getContext, setContext } from 'svelte';
import { readable } from 'svelte/store';
import { chatId, models, temporaryChat, audioQueue } from '$lib/stores';
import type { ChatContext } from '$lib/types';

export const setChatContext = (context: ChatContext) => setContext('chat', context);

const regularChat = readable(false);
const noWiloTitle = readable('');
const noWiloIntro = readable(null);

/** The enclosing chat's state, or the main chat's stores outside any chat. */
export const getChatContext = (): ChatContext =>
	getContext<ChatContext | undefined>('chat') ?? {
		chatId,
		models,
		isWilo: regularChat,
		wiloTitle: noWiloTitle,
		wiloIntro: noWiloIntro,
		temporary: temporaryChat,
		audioQueue
	};
