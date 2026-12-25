const MAX_REPLY_LENGTH = 1024 * 1024;

export async function readChatReplyStream(body, {
  initialAnswer = '', onAnswer, onStatus, onResult, requireSavedResult = false,
} = {}) {
  if (!body?.getReader) throw new Error('unreadable_stream');
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffered = '';
  let answer = initialAnswer;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      buffered += decoder.decode(value, { stream: !done });
      if (requireSavedResult && buffered.length > MAX_REPLY_LENGTH) throw new Error('invalid_reply');
      const frames = buffered.split(/\r?\n\r?\n/);
      buffered = frames.pop();
      if (done && !requireSavedResult && buffered) frames.push(buffered);
      for (const frame of frames) {
        const data = frame.split(/\r?\n/).filter(line => line.startsWith('data:'))
          .map(line => line.slice(5).replace(/^ /, '')).join('\n');
        if (!data) continue;
        if (data.trim() === '[DONE]') {
          if (requireSavedResult) throw new Error('unconfirmed');
          return;
        }
        let event;
        try {
          event = JSON.parse(data);
        } catch (error) {
          if (requireSavedResult) throw error;
          continue;
        }
        if (event?.error) throw new Error(event.error.code || 'unconfirmed');
        if (typeof event?.answer === 'string' && event.answer) {
          answer += event.answer;
          if (requireSavedResult && answer.length > MAX_REPLY_LENGTH) throw new Error('invalid_reply');
          onAnswer?.(answer);
        }
        if (event?.status?.type) onStatus?.(event.status);
        if (event?.results) {
          if (requireSavedResult && !event.results.ai_reply_message_id) continue;
          onResult?.(event.results, answer);
          if (requireSavedResult) return event.results;
        }
      }
      if (done) {
        if (requireSavedResult) throw new Error('unconfirmed');
        return;
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
