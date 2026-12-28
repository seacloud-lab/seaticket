const paths = require('./paths');

const entryFiles = {
  settings: '/profile-settings',
  orgAdmin: '/org-admin',
  sysAdmin: '/sys-admin',
  home: '/home',
  project: '/project',
  portal: '/portal',
  portalWidget: '/pages/portal-widget',
  eyeIcon: '/icon-page/eye-icon',
  moreIcon: '/icon-page/more',
  downIcon: '/icon-page/down',
};

const getEntries = (isEnvDevelopment) => {
  let entries = {};
  Object.keys(entryFiles).forEach(key => {
    let entry = [];
    if (isEnvDevelopment) {
      entry.push(require.resolve('react-dev-utils/webpackHotDevClient'));
    }
    entry.push(paths.appSrc + entryFiles[key]);
    entries[key] = entry;
  });
  return entries;
};

module.exports = getEntries;
