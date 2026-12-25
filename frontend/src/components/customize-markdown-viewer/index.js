import React from 'react';
import { MarkdownViewer, processor } from '@seafile/seafile-editor';
import classnames from 'classnames';
import PropTypes from 'prop-types';
import SlateMarkdownViewer from './slate-markdown-viewer';

import './index.css';

const propTypes = {
  value: PropTypes.string.isRequired,
  showTOC: PropTypes.bool,
};

// Windows old Wechat (3.0 or earlier) inner core is chrome 53 and don't support ECMA6, can't use seafile-editor markdownViewer
// Windows new Wechat (latest version 3.3.5) support seafile-editor markdownViewer
// so use dangerouslySetInnerHTML to preview
class CustomizeMarkdownViewer extends React.PureComponent {

  constructor(props) {
    super(props);
    this.state = {
      innerHtml: null,
    };
    this.isWindowsWechat = false;
    if (!props.resolveImage) this.checkBrowser();
  }

  checkBrowser = () => {
    if (window.chrome) {
      const appVersion = navigator.appVersion;
      const appVersionList = appVersion.split(' ');
      const index = appVersionList.findIndex((version) => version.indexOf('Chrome') >= 0);
      if (index === -1) return;
      let chromeVersion = appVersionList[index];
      chromeVersion = parseInt(chromeVersion?.slice(chromeVersion.indexOf('/') + 1));
      if (chromeVersion === 53 && navigator.appVersion && navigator.appVersion.includes('WindowsWechat')) {
        this.convertMarkdown(this.props.value);
        this.isWindowsWechat = true;
      }
    }
  };

  convertMarkdown = (mdFile) => {
    processor.process(mdFile).then((result) => {
      let innerHtml = String(result).replace(/<a /ig, '<a target="_blank" tabindex="-1"');
      this.setState({ innerHtml });
    });
  };

  handleLinkClickCapture = (event) => {
    const target = event.target;
    const link = target instanceof Element ? target.closest('[data-url]') : null;
    this.clickedLinkText = link?.textContent?.trim() || '';
  };

  handleLinkClick = (link) => {
    const { onLinkClick } = this.props;
    if (onLinkClick) {
      onLinkClick(link, this.clickedLinkText);
    }
    this.clickedLinkText = '';
  };

  render() {
    const { showTOC, value, beforeRenderCallback, onLinkClick, options, className, resolveImage, loadImages, ...props } = this.props;
    const validClassName = classnames('longtext-preview-container', className);
    if (this.isWindowsWechat) {
      return (
        <div className={validClassName}>
          <div className="longtext-container article" dangerouslySetInnerHTML={{ __html: this.state.innerHtml }}></div>
        </div>
      );
    }
    const Viewer = resolveImage ? SlateMarkdownViewer : MarkdownViewer;
    return (
      <div className={validClassName} onClickCapture={this.handleLinkClickCapture}>
        <Viewer
          value={value}
          isShowOutline={showTOC}
          beforeRenderCallback={beforeRenderCallback}
          onLinkClick={onLinkClick ? this.handleLinkClick : undefined}
          options={options}
          resolveImage={resolveImage}
          loadImages={loadImages}
          { ...props }
        />
      </div>
    );
  }
}

CustomizeMarkdownViewer.propTypes = propTypes;

export default CustomizeMarkdownViewer;
