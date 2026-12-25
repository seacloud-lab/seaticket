import React, { useState } from 'react';
import { Button, FormGroup, Input, Label } from 'reactstrap';
import copy from 'copy-to-clipboard';
import { SettingsItem, toaster } from '@/components';
import Icon from '@/components/icon';
import { gettext } from '@/constants';
import { Utils } from '@/utils/utils';
import { usePortalSettings } from '../hooks';

const ChatWidgetSettings = () => {
  const { settings, updateChatWidget, getChatWidgetCode } = usePortalSettings();
  const [origin, setOrigin] = useState('');
  const [busy, setBusy] = useState(false);
  const isPublic = settings.allow_anonymous && !settings.enable_password_protection;

  const save = async change => {
    setBusy(true);
    try {
      await updateChatWidget(change);
      if (change.allowed_origin) setOrigin('');
    } catch (error) {
      toaster.danger(Utils.getErrorMsg(error));
    } finally {
      setBusy(false);
    }
  };

  const copyCode = async id => {
    try {
      const code = await getChatWidgetCode(id);
      if (!code) {
        toaster.danger(gettext('Embed code is unavailable.'));
      } else if (copy(code)) {
        toaster.success(gettext('Copied'), { duration: 2, hasCloseButton: false });
      } else {
        toaster.danger(gettext('Copy failed'));
      }
    } catch (error) {
      toaster.danger(Utils.getErrorMsg(error));
    }
  };

  return (
    <SettingsItem title={gettext('Chat embedding')} className="mb-4">
      {!isPublic && (
        <p className="seaqa-tip-default font-size-12 mb-3">
          {gettext('Chat embedding requires anonymous access without password protection.')}
        </p>
      )}
      <form className="seaqa-project-portal-input-group-settings" onSubmit={event => {
        event.preventDefault();
        if (!busy && origin.trim()) save({ allowed_origin: origin.trim() });
      }}>
        <FormGroup className="mb-3">
          <Label for="portal-chat-widget-origin">{gettext('Allowed website')}</Label>
          <div className="d-flex flex-wrap align-items-center">
            <Input
              id="portal-chat-widget-origin" className="flex-fill w-auto mr-2 my-1" type="url"
              placeholder="https://www.example.com" value={origin} maxLength={270}
              disabled={busy} onChange={event => setOrigin(event.target.value)} required
            />
            <Button type="submit" color="primary" disabled={busy || !origin.trim()}>{gettext('Add website')}</Button>
          </div>
        </FormGroup>
      </form>
      {(settings.chat_widgets || []).map(widget => (
        <div className="seaqa-project-portal-input-group-settings d-flex flex-wrap align-items-center border-top py-2" key={widget.id}>
          <Label className="d-flex align-items-center flex-fill mr-2 my-1 pl-4 text-break">
            <Input
              type="checkbox" checked={widget.enabled} disabled={busy}
              aria-label={`${gettext('Enabled')}: ${widget.allowed_origin}`}
              onChange={event => save({ id: widget.id, enabled: event.target.checked })}
            />
            {widget.allowed_origin}
          </Label>
          <Button
            type="button" color="secondary" outline size="sm" className="mr-2"
            title={gettext('Copy embed code')} aria-label={gettext('Copy embed code')}
            disabled={busy || !widget.enabled || !isPublic} onClick={() => copyCode(widget.id)}
          >
            <Icon symbol="copy" />
          </Button>
          <Button
            type="button" color="secondary" outline size="sm" title={gettext('Remove')} aria-label={gettext('Remove')}
            disabled={busy} onClick={() => {
              if (window.confirm(gettext('Remove this widget installation?'))) save({ remove: widget.id });
            }}
          >
            <Icon symbol="delete" />
          </Button>
        </div>
      ))}
    </SettingsItem>
  );
};

export default ChatWidgetSettings;
