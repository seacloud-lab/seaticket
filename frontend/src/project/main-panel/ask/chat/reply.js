import { CHAT_MESSAGE_TYPE } from '../constants';
import { ChatMessage } from '../models';
import { readChatReplyStream } from './utils/stream';

export function createReplyDraft({ answer = '', statusText = '' } = {}) {
  return new ChatMessage({
    id: 'typing',
    message: {
      [CHAT_MESSAGE_TYPE.TEXT]: statusText,
      [CHAT_MESSAGE_TYPE.AI_REPLY]: answer,
      [CHAT_MESSAGE_TYPE.SOURCES]: [],
      [CHAT_MESSAGE_TYPE.THOUGHT_PROCESS]: 'disabled',
    },
    type: CHAT_MESSAGE_TYPE.GROUP,
  });
}

export async function receiveChatReply(response, {
  initialAnswer, onDraft, onResult, showStatus = false, requireSavedResult = false,
}) {
  if (response.headers.get('content-type')?.startsWith('text/event-stream')) {
    return readChatReplyStream(response.body, {
      initialAnswer,
      requireSavedResult,
      onResult,
      onAnswer: answer => onDraft(createReplyDraft({ answer })),
      onStatus: showStatus ? status => {
        const statusText = status.type + (status.detail ? ` (${status.detail})` : '');
        onDraft(createReplyDraft({ statusText }));
      } : undefined,
    });
  }

  const result = await response.json();
  if (requireSavedResult && !result?.ai_reply_message_id) throw new Error('unconfirmed');
  onResult(result, initialAnswer);
}
