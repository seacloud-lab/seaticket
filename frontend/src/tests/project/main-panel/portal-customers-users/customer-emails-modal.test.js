import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { portalAPI } from '@/portal/api';
import CustomerEmailsModal from '@/project/main-panel/portal-customers-users/customer-emails-modal';

jest.mock('@/constants', () => ({
  gettext: text => text,
  PERMISSION_TYPES: { READ_ONLY: 'r' },
}));

jest.mock('@/components', () => ({
  ModalHeader: ({ children }) => <header>{children}</header>,
}));

jest.mock('@/portal/api', () => ({
  portalAPI: { listCustomerEmails: jest.fn() },
}));

jest.mock('@/project/components/resource-details-dialog', () => ({
  __esModule: true,
  default: ({ resource, switchResource, onToggle }) => (
    <div role="dialog" aria-label="Email details">
      <span>{resource.title}</span>
      <span>{`${resource.type}:${resource.connection_id}:${resource._id}`}</span>
      <button type="button" onClick={() => switchResource(1)}>next email</button>
      <button type="button" onClick={onToggle}>close details</button>
    </div>
  ),
}));

jest.mock('@/project/main-panel/tickets/constants', () => ({
  TICKET_STATE_OPTIONS: [],
}));

jest.mock('@/project/main-panel/connections/constants', () => ({
  CONNECTION_TYPE: { EMAIL: 'email' },
}));

jest.mock('@/project/utils', () => ({
  getInternalNetworkAddress: jest.fn(),
}));

jest.mock('@/sea-metadata', () => {
  const React = require('react');

  const SeaMetadataMock = React.forwardRef(({ api, expandRow }, ref) => {
    const [rows, setRows] = React.useState([]);

    React.useImperativeHandle(ref, () => ({
      getOrderRows: () => rows,
    }), [rows]);

    React.useEffect(() => {
      api.getMetadata().then(({ data }) => {
        setRows(data.rows.map(row => ({ ...row, _id: row._pk })));
      });
    }, [api]);

    return (
      <div className="sea-metadata-instance">
        {rows.map(row => (
          <button
            type="button"
            key={row._pk}
            onClick={() => expandRow(row)}
            data-testid="email-row"
          >
            {row.title}
          </button>
        ))}
      </div>
    );
  });

  return {
    __esModule: true,
    default: SeaMetadataMock,
    CellType: jest.requireActual('@/sea-metadata/constants').CellType,
    useMetadataController: () => ({}),
  };
});

jest.mock('@/sea-metadata/controller-provider', () => ({
  withSeaMetadataController: Component => Component,
}));

let root;
let container;

const originalActEnvironment = global.IS_REACT_ACT_ENVIRONMENT;

beforeAll(() => {
  global.IS_REACT_ACT_ENVIRONMENT = true;
});

afterAll(() => {
  global.IS_REACT_ACT_ENVIRONMENT = originalActEnvironment;
});

beforeEach(() => {
  jest.clearAllMocks();
  portalAPI.listCustomerEmails.mockResolvedValue({
    data: {
      records: [
        { _pk: 42, title: 'Payment issue', connection_id: 7 },
        { _pk: 43, title: 'Invoice request', connection_id: 8 },
      ],
      has_more: false,
    },
  });

  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

async function renderCustomerEmails() {
  await act(async () => {
    root.render(
      <CustomerEmailsModal
        projectUuid="project"
        customer={{ id: 1, name: 'Customer' }}
        onClose={() => {}}
      />,
    );
  });
  return document.querySelector('.portal-customer-emails-dialog');
}

it('loads and renders customer emails', async () => {
  const modal = await renderCustomerEmails();

  expect(portalAPI.listCustomerEmails).toHaveBeenCalledWith(
    'project',
    1,
    { start: 0, limit: 1000 },
  );
  expect(modal.textContent).toContain('Emails for Customer');
  expect([...modal.querySelectorAll('[data-testid="email-row"]')].map(row => row.textContent)).toEqual([
    'Payment issue',
    'Invoice request',
  ]);
});

it('opens, switches and closes email row details', async () => {
  const modal = await renderCustomerEmails();
  const detailsSelector = '[aria-label="Email details"]';

  await act(async () => {
    modal.querySelector('[data-testid="email-row"]').click();
  });

  const details = modal.querySelector(detailsSelector);
  expect(details.textContent).toContain('Payment issue');
  expect(details.textContent).toContain('email:7:42');

  await act(async () => {
    details.querySelector('button').click();
  });
  expect(details.textContent).toContain('Invoice request');
  expect(details.textContent).toContain('email:8:43');

  await act(async () => {
    details.querySelector('button:last-child').click();
  });
  expect(modal.querySelector(detailsSelector)).toBeNull();
});
