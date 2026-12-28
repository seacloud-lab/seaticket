import React, { useCallback, useRef, useState } from 'react';
import { FormGroup, Input, Label } from 'reactstrap';
import { SaveStatus, SettingsItem } from '@/components';
import { SAVE_STATUS_TYPE } from '@/components/save-status/constants';
import { gettext } from '@/constants';
import { isEnterWithoutComposition } from '@/utils/hotkey';
import { normalizePortalExternalLinkUrl } from '@/utils/portal-external-link';
import { Utils } from '@/utils/utils';
import { usePortalSettings } from '../hooks';
import { getInputCheckError } from '../utils';

import './index.css';

const getNormalizedUrl = (value) => {
  const trimmedUrl = value.trim();
  return trimmedUrl ? normalizePortalExternalLinkUrl(trimmedUrl) : '';
};

const ExternalLinkSettings = () => {
  const { settings, updateSettings } = usePortalSettings();
  const savedUrlRef = useRef(normalizePortalExternalLinkUrl(settings.portal_external_link));
  const requestedUrlRef = useRef(savedUrlRef.current);
  const [url, setUrl] = useState(savedUrlRef.current);
  const urlRef = useRef(url);
  const draftVersionRef = useRef(0);
  const saveSequenceRef = useRef(0);
  const statusSaveRef = useRef(null);

  const updateUrl = useCallback((nextUrl) => {
    urlRef.current = nextUrl;
    setUrl(nextUrl);
  }, []);

  const handleSave = useCallback((responder) => {
    const saveSequence = ++saveSequenceRef.current;
    const trimmedUrl = urlRef.current.trim();
    const safeUrl = trimmedUrl ? normalizePortalExternalLinkUrl(trimmedUrl) : '';
    if (trimmedUrl && !safeUrl) {
      responder({ error: getInputCheckError(gettext('Please enter a valid URL.')) });
      return;
    }
    if (safeUrl === requestedUrlRef.current) {
      updateUrl(safeUrl);
      responder();
      return;
    }
    requestedUrlRef.current = safeUrl;
    const draftVersion = draftVersionRef.current;
    updateSettings({ portal_external_link: safeUrl }, ({ error } = {}) => {
      if (!error) {
        savedUrlRef.current = safeUrl;
        if (draftVersionRef.current === draftVersion) {
          updateUrl(safeUrl);
        }
        responder({ error });
        return;
      }
      if (requestedUrlRef.current === safeUrl) {
        requestedUrlRef.current = savedUrlRef.current;
      }
      if (saveSequence !== saveSequenceRef.current) {
        responder({ error });
        return;
      }
      const currentSafeUrl = getNormalizedUrl(urlRef.current);
      const hasDraftChanged = draftVersionRef.current !== draftVersion;
      if (currentSafeUrl === safeUrl) {
        updateUrl(savedUrlRef.current);
      }
      if (hasDraftChanged) {
        statusSaveRef.current?.setStatus(SAVE_STATUS_TYPE.SAVE_ERROR, Utils.getErrorMsg(error));
      }
      responder({ error });
    });
  }, [updateSettings, updateUrl]);

  const handleChange = useCallback((event, onContentChange) => {
    draftVersionRef.current += 1;
    onContentChange();
    updateUrl(event.target.value);
  }, [updateUrl]);

  const handleBlur = useCallback((callback) => {
    const trimmedUrl = urlRef.current.trim();
    const safeUrl = trimmedUrl ? normalizePortalExternalLinkUrl(trimmedUrl) : '';
    if ((trimmedUrl && !safeUrl) || safeUrl !== requestedUrlRef.current) {
      callback();
      return;
    }
    if (urlRef.current !== safeUrl) {
      draftVersionRef.current += 1;
      updateUrl(safeUrl);
    }
  }, [updateUrl]);

  const handleKeyDown = useCallback((event) => {
    if (isEnterWithoutComposition(event)) {
      event.preventDefault();
      event.target.blur();
    }
  }, []);

  return (
    <SettingsItem title={gettext('Header navigation')} className="seaqa-portal-external-link-settings">
      <SaveStatus type="custom input" callback={handleSave} ref={statusSaveRef}>
        {({ callback, onContentChange, saveStatus }) => (
          <FormGroup className="mb-0">
            <p className="seaqa-tip-default font-size-12 line-height-20 mb-3">
              {gettext('Add a link to the official website in the portal header navigation. It opens in a new tab.')}
            </p>
            <Label className="d-inline-flex align-items-center gap-2">
              <span>{gettext('Official website URL')}</span>
              {saveStatus}
            </Label>
            <Input
              type="text"
              className="seaqa-portal-external-link-input"
              value={url}
              placeholder="https://example.com"
              spellCheck={false}
              autoComplete="off"
              onChange={event => handleChange(event, onContentChange)}
              onBlur={() => handleBlur(callback)}
              onKeyDown={handleKeyDown}
            />
          </FormGroup>
        )}
      </SaveStatus>
    </SettingsItem>
  );
};

export default ExternalLinkSettings;
