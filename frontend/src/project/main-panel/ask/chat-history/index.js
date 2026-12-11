import React, { useMemo } from 'react';
import PropTypes from 'prop-types';
import { CHAT_MESSAGE_TYPE } from '../constants';
import CommonMessage from './common-message';
import MessageBox from './message-box';

import './index.css';

const ChatHistory = ({ chat, sessionId, settings, projectUuid, projectName, workspaceID, displayOperations = true, usePublicSourceLinks = false }) => {
  const { _id, dbId = null, messageId = '', message, isUserSpeak, type, isApplied = false } = chat;

  const chatId = useMemo(() => _id || '', [_id]);

  const showOperations = useMemo(() => {
    if (!displayOperations) return false;
    if (isUserSpeak) return false;
    if (type === CHAT_MESSAGE_TYPE.TIP) return false;
    if (message[CHAT_MESSAGE_TYPE.SUGGESTIONS]) return false;
    if (chatId === 'typing') return false;
    return true;
  }, [displayOperations, chatId, isUserSpeak, type, message]);

  if (Object.keys(message).length === 0) return null;

  return (
    <MessageBox isUserSpeak={isUserSpeak}>
      <CommonMessage
        message={message}
        isApplied={isApplied}
        chatId={chatId}
        dbMessageId={dbId}
        serverMessageId={messageId}
        sessionId={sessionId}
        settings={settings}
        projectUuid={projectUuid}
        projectName={projectName}
        workspaceID={workspaceID}
        showOperations={showOperations}
        usePublicSourceLinks={usePublicSourceLinks}
      />
    </MessageBox>
  );
};

ChatHistory.propTypes = {
  chat: PropTypes.object,
};

export default ChatHistory;
