import React, { useCallback, useRef, useState, useEffect, useMemo } from 'react';
import classnames from 'classnames';
import { CenteredLoading, Icon, toaster, SecondaryBtn } from '@/components';
import { gettext, username } from '@/constants';
import { EVENT_BUS_TYPE } from '@/project/constants';
import eventBus from '@/utils/event-bus';
import { Utils } from '@/utils/utils';
import ChatHeader from '../chat-header';
import ChatHistory from '../chat-history';
import ChatInput from '../chat-input';
import { Thinking } from '../components';
import { ASK_PAGE_SLUG_ID, CHAT_MESSAGE_TYPE } from '../constants';
import { AIChatToolsProvider, DocumentsProvider, useAskPage, useSessions, useDocuments } from '../hooks';
import { ChatMessage, ChatSession } from '../models';
import { initMessages } from '../utils';
import { createReplyDraft, receiveChatReply } from './reply';

import './index.css';

const ManagedChat = ({ sessionId, projectUuid, settings, projectName, workspaceID, allowedAttachmentSources, canSelectModel, enableSkills = true, skillCommands = [], api, renderOperation, customHeaderTitle, usePublicSourceLinks = false }) => {
  const [isReply, setReply] = useState(false);
  const [loading, setLoading] = useState(true);
  const [chatHistories, setChatHistories] = useState([]);
  const [clearContext, setClearContext] = useState(false);
  const [isStartingChatFromConversation, setIsStartingChatFromConversation] = useState(false);
  const [fetchedSession, setFetchedSession] = useState(null);

  const timer = useRef(null);
  const wrapperRef = useRef(null);
  const chatHistoryContentRef = useRef(null);
  const messageInputRef = useRef(null);
  const currentSessionId = useRef('');
  const newSessionProblem = useRef('');
  const aiReplyStreamTimer = useRef('');
  const pendingTitleQueryBySession = useRef({});
  const requestedTitleSessionSet = useRef(new Set());

  const { isShowSessions, sessions, teamSessions, createSession, startChatFromConversation, modifyLocalSession, getChatMessage } = useSessions();
  const { togglePageSlugId } = useAskPage();
  const { isShowDocuments, documents } = useDocuments();

  const isSmall = useMemo(() => {
    if (isShowDocuments && Array.isArray(documents) && documents.length > 0) return true;
    if (isShowSessions) return true;
    return false;
  }, [isShowDocuments, documents, isShowSessions]);

  const session = useMemo(() => {
    if (sessionId === ASK_PAGE_SLUG_ID.NEW) return null;
    return sessions.find(s => s._id === sessionId) || teamSessions.find(s => s._id === sessionId) || (fetchedSession?._id === sessionId ? fetchedSession : null);
  }, [sessionId, sessions, teamSessions, fetchedSession]);

  const isSharedByOther = useMemo(() => {
    return Boolean(session?.is_shared && session.username && session.username !== username);
  }, [session]);

  const readOnly = useMemo(() => {
    return Boolean(session?.running_task || isSharedByOther);
  }, [session?.running_task, isSharedByOther]);

  const jumpToBottom = useCallback((delay = 1) => {
    if (timer.current) {
      clearTimeout(timer.current);
      timer.current = null;
    }
    if (!chatHistoryContentRef.current) return;
    timer.current = setTimeout(() => {
      chatHistoryContentRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end', inline: 'nearest' });
    }, delay);
  }, [chatHistoryContentRef, timer]);

  const updateChatHistories = useCallback((newChatHistories, isReply, callback) => {
    setChatHistories(newChatHistories);
    callback && callback();
    jumpToBottom(isReply ? 10 : 50);
  }, [jumpToBottom]);

  const triggerTitleGeneration = useCallback((targetSessionId, aiReply = '') => {
    const query = pendingTitleQueryBySession.current[targetSessionId];
    if (!query) return;
    if (requestedTitleSessionSet.current.has(targetSessionId)) return;
    if (!api?.generateChatSessionTitle) return;

    requestedTitleSessionSet.current.add(targetSessionId);
    api.generateChatSessionTitle(projectUuid, targetSessionId, {
      query,
      ai_reply: aiReply || '',
    }).then((res) => {
      const sessionName = res?.data?.session_name;
      if (sessionName) {
        modifyLocalSession(targetSessionId, { name: sessionName });
      }
    }).catch(() => {
      // ignore title generation error to avoid blocking chat flow
    }).finally(() => {
      delete pendingTitleQueryBySession.current[targetSessionId];
    });
  }, [api, projectUuid, modifyLocalSession]);

  const sendMessage = useCallback(({ message, attachments, model, clearContext }) => {
    const validMessage = message.trim();
    if (!validMessage) {
      messageInputRef.current?.focusInput();
      return;
    }
    const newChatHistories = chatHistories.slice(0);
    newChatHistories.push(new ChatMessage({
      message: {
        [CHAT_MESSAGE_TYPE.TEXT]: validMessage,
        [CHAT_MESSAGE_TYPE.ATTACHMENTS]: attachments,
      },
      isUserSpeak: true,
    }));
    updateChatHistories(newChatHistories, false, () => {
      messageInputRef.current?.clearInput();
    });

    if (sessionId !== ASK_PAGE_SLUG_ID.NEW) {
      eventBus.dispatch(EVENT_BUS_TYPE.ASK_QUESTION, { sessionId, message: validMessage, attachments, model, clearContext });
      return;
    }
    createSession(validMessage.slice(0, 100)).then(session => {
      const newSessionId = session._id;
      pendingTitleQueryBySession.current[newSessionId] = validMessage;
      currentSessionId.current = newSessionId;
      newSessionProblem.current = '';
      togglePageSlugId(newSessionId);
      setTimeout(() => {
        eventBus.dispatch(EVENT_BUS_TYPE.ASK_QUESTION, { sessionId: newSessionId, message: validMessage, attachments, model });
      }, 3);
    });
  }, [sessionId, chatHistories, updateChatHistories, togglePageSlugId, createSession]);

  const toggleClearContext = useCallback(() => {
    let newChatHistories = chatHistories.slice(0);
    if (!clearContext) {
      newChatHistories.push(
        new ChatMessage({
          message: '<break_context>',
          id: 'customize_break_context',
        })
      );
      updateChatHistories(newChatHistories);
    } else {
      const lastChat = newChatHistories[newChatHistories.length - 1];
      if (lastChat._id === 'customize_break_context') {
        newChatHistories = newChatHistories.slice(0, -1);
        updateChatHistories(newChatHistories);
      }
    }
    setClearContext(!clearContext);
  }, [clearContext, chatHistories, updateChatHistories]);

  const resetClearContext = useCallback(() => {
    setClearContext(false);
  }, []);

  const handleStartChatFromConversation = useCallback(() => {
    if (!session?._id || !startChatFromConversation || isStartingChatFromConversation) return;
    setIsStartingChatFromConversation(true);
    startChatFromConversation(session._id).finally(() => {
      setIsStartingChatFromConversation(false);
    });
  }, [session, startChatFromConversation, isStartingChatFromConversation]);

  useEffect(() => {
    if (currentSessionId.current === sessionId) return;
    setClearContext(false);
    const problem = messageInputRef.current?.getProblem() || '';
    if (currentSessionId.current !== ASK_PAGE_SLUG_ID.NEW) {
      modifyLocalSession(currentSessionId.current, { problem });
    } else {
      newSessionProblem.current = problem;
    }

    currentSessionId.current = sessionId;
    setFetchedSession(null);
    updateChatHistories([]);
    setLoading(true);

    // new blank chat
    if (sessionId === ASK_PAGE_SLUG_ID.NEW) {
      setLoading(false);
      return;
    }

    api.getChatMessages(projectUuid, sessionId).then(res => {
      const { session: sessionData, messages: historyMessages, running_task, running_task_is_stream, user_input, streamed_data, streamed_length } = res.data;
      if (sessionData) {
        setFetchedSession(new ChatSession({ ...sessionData, running_task: Boolean(running_task) }));
        modifyLocalSession(sessionId, { running_task: Boolean(running_task) });
      }
      let messages = initMessages(historyMessages);

      if (running_task) {
        setReply(true);
        const { message, attachments } = user_input;
        messages.push(new ChatMessage({
          message: {
            [CHAT_MESSAGE_TYPE.TEXT]: message,
            [CHAT_MESSAGE_TYPE.ATTACHMENTS]: attachments,
          },
          isUserSpeak: true,
        }));
        if (running_task_is_stream) {
          messages.push(createReplyDraft({ answer: streamed_data?.answer || '' }));
          setReply(false);
        }
      }

      updateChatHistories(messages);
      setLoading(false);

      if (running_task) {
        getChatMessage(sessionId, running_task_is_stream || false, streamed_length);
      }
    }).catch(error => {
      const errorMessage = Utils.getErrorMsg(error);
      toaster.danger(errorMessage);
      setLoading(false);
    });
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  useEffect(() => {
    setReply(Boolean(session?.is_replying));
  }, [session?.is_replying]);

  useEffect(() => {
    if (sessionId !== ASK_PAGE_SLUG_ID.NEW) {
      messageInputRef.current?.setAsk([session?.problem || '']);
    } else {
      messageInputRef.current?.setAsk([newSessionProblem.current || '']);
    }
  }, [sessionId, session?.problem]);

  useEffect(() => {
    const unsubscribeAIReply = eventBus.subscribe(EVENT_BUS_TYPE.AI_REPLY, (reply_session_id, { data, error }, callback) => {
      modifyLocalSession(reply_session_id, { is_replying: false, running_task: false });
      if (reply_session_id !== sessionId) {
        callback && callback(reply_session_id, true);
        return;
      }
      setReply(false);
      let newChatHistories = chatHistories.slice(0);
      if (error) {
        const errorMessage = Utils.getErrorMsg(error);
        newChatHistories.push(new ChatMessage({
          message: { [CHAT_MESSAGE_TYPE.TEXT]: gettext(errorMessage) },
          type: CHAT_MESSAGE_TYPE.ERROR
        }));
        updateChatHistories(newChatHistories, false);
        callback && callback(reply_session_id, false);
        return;
      }
      const { ai_reply = '', sources = [], user_message_id: userMessageId, ai_reply_message_id: aiReplyMessageId } = data;
      triggerTitleGeneration(reply_session_id, ai_reply);
      const messageIndex = newChatHistories.findIndex(c => c._id === aiReplyMessageId);
      if (messageIndex > -1) return;
      let newChatData = {
        [CHAT_MESSAGE_TYPE.AI_REPLY]: ai_reply,
        [CHAT_MESSAGE_TYPE.SOURCES]: sources,
        [CHAT_MESSAGE_TYPE.THOUGHT_PROCESS]: data.thought_process,
      };
      newChatHistories[newChatHistories.length - 1]._id = userMessageId;
      newChatHistories.push(new ChatMessage({
        _id: aiReplyMessageId,
        message: newChatData,
        type: CHAT_MESSAGE_TYPE.GROUP
      }));
      updateChatHistories(newChatHistories, false);
      callback && callback(reply_session_id, false);
    });
    const unsubscribeAIStreamReply = eventBus.subscribe(EVENT_BUS_TYPE.AI_STREAM_REPLY, (reply_session_id, { res, error }, callback) => {
      modifyLocalSession(reply_session_id, { is_replying: false });
      if (reply_session_id !== sessionId) {
        callback && callback(reply_session_id, true);
        return;
      }
      setReply(false);
      const lastMessage = chatHistories[chatHistories.length - 1];
      const previousDraft = lastMessage?._id === 'typing' ? lastMessage : null;
      const history = previousDraft ? chatHistories.slice(0, -1) : chatHistories;
      const finish = () => {
        modifyLocalSession(reply_session_id, { running_task: false });
        callback && callback(reply_session_id);
      };
      const showError = error => {
        const errorMessage = error ? Utils.getErrorMsg(error) : gettext('Error');
        const errorMessageEntry = new ChatMessage({
          message: { [CHAT_MESSAGE_TYPE.TEXT]: errorMessage },
          type: CHAT_MESSAGE_TYPE.ERROR
        });
        updateChatHistories([...history, errorMessageEntry], false);
      };

      if (error || !res?.ok) {
        showError(error);
        finish();
        return;
      }

      let hasResult = false;
      receiveChatReply(res, {
        initialAnswer: previousDraft?.message[CHAT_MESSAGE_TYPE.AI_REPLY],
        showStatus: true,
        onDraft: draft => {
          if (!hasResult && currentSessionId.current === reply_session_id) {
            updateChatHistories([...history, draft], false);
          }
        },
        onResult: (result, answer) => {
          if (hasResult) return;
          hasResult = true;
          const { ai_reply = '', sources = [], user_message_id: userMessageId, ai_reply_message_id: aiReplyMessageId, attachments } = result;
          triggerTitleGeneration(reply_session_id, ai_reply || answer);
          if (currentSessionId.current !== reply_session_id || history.some(message => message._id === aiReplyMessageId)) return;
          const nextHistory = history.slice(0);
          const lastIndex = nextHistory.length - 1;
          if (lastIndex >= 0) {
            const last = nextHistory[lastIndex];
            nextHistory[lastIndex] = {
              ...last,
              _id: userMessageId ?? last._id,
              message: {
                ...last.message,
                [CHAT_MESSAGE_TYPE.ATTACHMENTS]: attachments ?? last.message[CHAT_MESSAGE_TYPE.ATTACHMENTS],
              },
            };
          }
          nextHistory.push(new ChatMessage({
            id: aiReplyMessageId,
            message: {
              [CHAT_MESSAGE_TYPE.AI_REPLY]: ai_reply,
              [CHAT_MESSAGE_TYPE.SOURCES]: sources,
              [CHAT_MESSAGE_TYPE.THOUGHT_PROCESS]: result.thought_process,
            },
            type: CHAT_MESSAGE_TYPE.GROUP,
          }));
          updateChatHistories(nextHistory, false);
        },
      }).catch(error => {
        if (!hasResult && currentSessionId.current === reply_session_id) showError(error);
      }).finally(finish);
    });
    return () => {
      unsubscribeAIReply();
      unsubscribeAIStreamReply();
    };
  }, [sessionId, chatHistories, modifyLocalSession, triggerTitleGeneration, updateChatHistories]);

  useEffect(() => {
    aiReplyStreamTimer.current && clearTimeout(aiReplyStreamTimer.current);
    aiReplyStreamTimer.current = null;
  }, [sessionId]);

  const isEmpty = chatHistories.length === 0 && !loading;
  const _isReply = loading || isReply;
  const operationContent = renderOperation && renderOperation();
  const isNewChat = sessionId === ASK_PAGE_SLUG_ID.NEW;

  return (
    <ChatView
      wrapperRef={wrapperRef}
      contentRef={chatHistoryContentRef}
      inputRef={messageInputRef}
      inputProps={{ readOnly, projectUuid, allowedAttachmentSources, canSelectModel, enableSkills, skillCommands, sendMessage, clearContext, resetClearContext, api }}
      chatHistories={chatHistories}
      projectUuid={projectUuid}
      projectName={projectName}
      workspaceID={workspaceID}
      settings={settings}
      usePublicSourceLinks={usePublicSourceLinks}
      loading={loading}
      isReply={isReply}
      isNewChat={isNewChat}
      isSmall={isSmall}
      operationContent={operationContent}
      header={!isNewChat && (
        <ChatHeader
          isReply={_isReply}
          readOnly={readOnly}
          hasHistoryMessages={!isEmpty}
          session={session}
          isEmpty={isEmpty}
          toggleClearContext={toggleClearContext}
          customHeaderTitle={customHeaderTitle}
        />
      )}
      footer={isSharedByOther && !session?.running_task && startChatFromConversation ? (
        <div className="seaqa-ai-ask-shared-readonly-footer">
          <SecondaryBtn
            icon={isStartingChatFromConversation ? 'loading' : 'copy'}
            text={gettext('Start a new chat from this conversation')}
            doing={isStartingChatFromConversation}
            onClick={handleStartChatFromConversation}
          />
        </div>
      ) : null}
    />
  );
};

const ChatView = ({
  wrapperRef, bodyRef, contentRef, inputRef, inputProps, chatHistories, loading, isReply,
  isNewChat, isSmall, operationContent, header, footer, notice,
  projectUuid, projectName, workspaceID, settings, usePublicSourceLinks,
  embedded = false, resolveImage, thinking = isReply,
}) => {
  const isEmpty = chatHistories.length === 0 && !loading;
  return (
    <div className={classnames('seaqa-ai-ask-wrapper', {
      'empty': isEmpty && isNewChat, 's': isSmall, 'has-header': !!header,
      'seaqa-ai-ask-wrapper--embedded': embedded,
    })} ref={wrapperRef}>
      {operationContent && (
        <div className="chat-header-operation-wrapper">{operationContent}</div>
      )}
      {header && (
        <div className="seaqa-ai-ask-chats-header">
          {header}
        </div>
      )}
      <div className="seaqa-ai-ask-chats-body" ref={bodyRef} role={embedded ? 'log' : undefined} aria-label={embedded ? gettext('Messages') : undefined}>
        <div className={classnames('seaqa-ai-ask-chats', { 'pb-0': isEmpty && !embedded, 'justify-content-center': isEmpty && !isNewChat })} ref={contentRef}>
          {isEmpty && (
            <div className="seaqa-ai-ask-chats-tip">
              <Icon symbol="chat-decoration" className="seaqa-ai-ask-chats-tip-icon" />
              <div className="seaqa-ai-ask-chats-tip-title">{gettext('How can I help you?')}</div>
              {!embedded && (
                <div className="seaqa-ai-ask-chats-tip-description">
                  {gettext('You can say "Help solve the following issue: <issue description>" to let AI solve the issue by searching knowledge bases.')}
                </div>
              )}
            </div>
          )}
          {!loading && chatHistories.map((chat, chatIndex) => {
            return (
              <ChatHistory
                key={`chat-${chatIndex}-${chat._id || ''}`}
                chat={chat}
                settings={settings}
                projectUuid={projectUuid}
                projectName={projectName}
                workspaceID={workspaceID}
                embedded={embedded}
                displayOperations={!embedded}
                usePublicSourceLinks={usePublicSourceLinks}
                resolveImage={resolveImage}
              />
            );
          })}
          {!loading && thinking && (<Thinking />)}
          {loading && (<CenteredLoading className="flex-1" />)}
        </div>
      </div>
      <div className="seaqa-ai-ask-chats-footer">
        {notice && <div className="seaqa-ai-ask-chats-notice">{notice}</div>}
        {footer || (
          <ChatInput
            ref={inputRef}
            isReply={loading || isReply}
            placeholder={isEmpty ? undefined : ''}
            {...inputProps}
          />
        )}
      </div>
    </div>
  );
};

const EmbeddedChat = ({ conversation }) => {
  const {
    messages, onMessagesChange, inputRef, sendMessage, readOnly, inputLabel, placeholder, maxLength,
    isReply, notice, resolveImage,
  } = conversation;
  const [pending, setPending] = useState('');
  const [draft, setDraft] = useState(null);
  const bodyRef = useRef(null);
  const history = useMemo(() => initMessages(messages).map((message, index) => ({
    ...message, _id: String(messages[index].id),
  })), [messages]);
  const histories = [...history];
  if (pending) {
    histories.push(new ChatMessage({
      id: 'pending-question', message: { [CHAT_MESSAGE_TYPE.TEXT]: pending }, isUserSpeak: true,
    }));
  }
  if (draft) histories.push(draft);

  useEffect(() => {
    const element = bodyRef.current;
    if (element) element.scrollTop = element.scrollHeight;
  }, [history, pending, draft]);

  const handleSend = input => sendMessage(input, async (query, requestReply) => {
    inputRef.current?.clearInput();
    setPending(query);
    try {
      await receiveChatReply(await requestReply(), {
        requireSavedResult: true,
        onDraft: setDraft,
        onResult: result => onMessagesChange(previous => [
          ...previous,
          { id: result.user_message_id || `q-${result.ai_reply_message_id}`, role: 'user', content: query },
          { id: result.ai_reply_message_id, role: 'assistant', content: result.ai_reply, sources: result.sources },
        ]),
      });
    } finally {
      setPending('');
      setDraft(null);
    }
  });

  return (
    <AIChatToolsProvider allowAttachmentTransfer={false}>
      <DocumentsProvider>
        <ChatView
          embedded
          isNewChat={!histories.length}
          chatHistories={histories}
          inputRef={inputRef}
          bodyRef={bodyRef}
          isReply={isReply}
          thinking={isReply && !!pending && !draft}
          notice={notice}
          usePublicSourceLinks
          resolveImage={resolveImage}
          inputProps={{
            embedded: true, allowedAttachmentSources: [], canSelectModel: false, enableSkills: false,
            readOnly, sendMessage: handleSend, placeholder, inputLabel, maxLength,
          }}
        />
      </DocumentsProvider>
    </AIChatToolsProvider>
  );
};

const Chat = ({ conversation, ...props }) => {
  if (conversation) return <EmbeddedChat conversation={conversation} />;
  return <ManagedChat {...props} />;
};

export default Chat;
