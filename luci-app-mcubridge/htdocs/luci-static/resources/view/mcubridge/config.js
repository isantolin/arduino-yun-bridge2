'use strict';
'require view';
'require form';
'require uci';
'require request';

return view.extend({
	load: function () {
		return request.get(L.resource('view/mcubridge/config_schema.json')).then(function (res) {
			return res.json();
		}).catch(function () {
			return { properties: {} };
		});
	},

	render: function (schema) {
		var m, s, o;
		var props = (schema && schema.properties) ? schema.properties : {};

		function applySchemaDefault(opt, fieldName, assignDefault) {
			var spec = props[fieldName];
			if (!spec || spec.default === undefined || spec.default === null) return;
			if (spec.type === 'boolean') {
				opt.default = spec.default ? '1' : '0';
				return;
			}
			if (typeof spec.default === 'number' || (typeof spec.default === 'string' && spec.default !== '')) {
				var valStr = String(spec.default);
				opt.placeholder = valStr;
				if (assignDefault) {
					opt.default = valStr;
				}
			}
		}

		m = new form.Map('mcubridge', _('McuBridge Configuration'),
			_('Configure the McuBridge daemon which proxies RPC frames between the MCU and the Cloud. Runtime status snapshots are written to /tmp/mcubridge_status.json (tmpfs) and are cleared on reboot.'));

		s = m.section(form.TypedSection, 'general', _('Daemon Settings'));
		s.anonymous = true;
		s.addremove = false;

		o = s.option(form.Flag, 'enabled', _('Enable Daemon'));
		o.rmempty = false;
		o.default = '1';

		o = s.option(form.Flag, 'debug', _('Enable Debug Logging'));
		o.rmempty = false;
		applySchemaDefault(o, 'debug', true);

		o = s.option(form.Value, 'respawn_threshold', _('Respawn Threshold (s)'),
			_('Procd service respawn timeout threshold in seconds.'));
		o.datatype = 'uinteger';
		o.rmempty = true;
		applySchemaDefault(o, 'respawn_threshold', true);

		o = s.option(form.Value, 'respawn_timeout', _('Respawn Timeout (s)'),
			_('Procd service respawn restart delay timeout in seconds.'));
		o.datatype = 'uinteger';
		o.rmempty = true;
		applySchemaDefault(o, 'respawn_timeout', true);

		o = s.option(form.Value, 'respawn_retry', _('Respawn Retry Count'),
			_('Procd service respawn maximum retry count (0 for infinite).'));
		o.datatype = 'uinteger';
		o.rmempty = true;
		applySchemaDefault(o, 'respawn_retry', true);

		o = s.option(form.Value, 'serial_port', _('Serial Port'));
		o.rmempty = false;
		applySchemaDefault(o, 'serial_port', false);

		o = s.option(form.ListValue, 'serial_baud', _('Serial Baud Rate'));
		['2400', '4800', '9600', '19200', '38400', '57600', '115200', '230400', '460800', '500000', '921600', '1000000'].forEach(function (b) {
			o.value(b);
		});
		o.rmempty = false;
		applySchemaDefault(o, 'serial_baud', true);

		o = s.option(form.ListValue, 'serial_safe_baud', _('Safe Serial Baud Rate'),
			_('Initial baudrate for negotiation. Use 115200 for safety.'));
		['2400', '4800', '9600', '19200', '38400', '57600', '115200', '230400', '460800', '500000', '921600', '1000000'].forEach(function (b) {
			o.value(b);
		});
		o.rmempty = false;
		applySchemaDefault(o, 'serial_safe_baud', true);

		o = s.option(form.Value, 'cloud_host', _('Cloud Host'));
		o.rmempty = false;
		applySchemaDefault(o, 'cloud_host', false);

		o = s.option(form.Value, 'cloud_port', _('Cloud Port'));
		o.datatype = 'port';
		o.rmempty = false;
		applySchemaDefault(o, 'cloud_port', false);

		o = s.option(form.Flag, 'cloud_tls', _('Enable TLS/SSL'),
			_('Strongly recommended. Disabling TLS sends credentials and payloads in plaintext.'));
		o.rmempty = false;
		applySchemaDefault(o, 'cloud_tls', true);

		o = s.option(form.Flag, 'cloud_tls_insecure', _('Disable TLS Hostname Verification'),
			_('Skips only hostname matching, so connecting via IP works when the certificate SAN is a DNS name. The certificate chain is still verified against the CA file.'));
		o.depends('cloud_tls', '1');
		o.rmempty = true;
		applySchemaDefault(o, 'cloud_tls_insecure', true);

		o = s.option(form.Value, 'cloud_cafile', _('CA File Path'));
		o.depends('cloud_tls', '1');
		o.rmempty = true;
		applySchemaDefault(o, 'cloud_cafile', false);
		o.validate = function (section_id, value) {
			if (!value || value === '') return true;
			if (!value.startsWith('/')) return _('CA file path must be absolute.');
			return true;
		};

		o = s.option(form.Value, 'cloud_certfile', _('Client Certificate Path'),
			_('Optional. Only required if your Cloud Gateway enforces client certificates (mTLS).'));
		o.placeholder = '/etc/mcubridge/client.crt';
		o.depends('cloud_tls', '1');
		o.rmempty = true;

		o = s.option(form.Value, 'cloud_keyfile', _('Client Key Path'),
			_('Optional. Only required if your Cloud Gateway enforces client certificates (mTLS).'));
		o.placeholder = '/etc/mcubridge/client.key';
		o.depends('cloud_tls', '1');
		o.rmempty = true;

		o = s.option(form.Value, 'topic_prefix', _('Topic Prefix'),
			_('Base prefix used for messages (for example br/d/<pin>).'));
		o.rmempty = false;
		applySchemaDefault(o, 'topic_prefix', false);
		o.validate = function (section_id, value) {
			if (!value || value === '') return _('Topic prefix cannot be empty.');
			if (/[#+]/.test(value)) return _('Topic prefix cannot contain wildcards.');
			return true;
		};

		o = s.option(form.Value, 'cloud_spool_dir', _('Cloud Spool Directory'),
			_('Directory used to spool messages when the Cloud Gateway is unavailable. Keep this on /tmp (tmpfs) or an external mount to avoid Flash wear.'));
		o.rmempty = false;
		applySchemaDefault(o, 'cloud_spool_dir', false);
		o.validate = function (section_id, value) {
			if (!value || value === '') return _('Spool directory cannot be empty.');
			if (!value.startsWith('/tmp')) return _('For Flash safety, spool directory must be under /tmp.');
			return true;
		};

		o = s.option(form.Value, 'file_system_root', _('File System Root'),
			_('Persistent storage for MPU files (ADR-0007). The default /srv/mcubridge/files lives on the router flash: keep the quota small. Prefer a mounted SD card (/mnt/<device>/...) for frequent writes. Paths under /tmp are lost on reboot.'));
		o.rmempty = false;
		applySchemaDefault(o, 'file_system_root', false);
		o.validate = function (section_id, value) {
			if (!value || value.charAt(0) !== '/') return _('Use an absolute path.');
			if (/(^|\/)\.\.(\/|$)/.test(value)) return _('Path must not contain "..".');
			return true;
		};

		o = s.option(form.Value, 'process_timeout', _('Process Timeout (s)'));
		o.datatype = 'uinteger';
		o.rmempty = false;
		applySchemaDefault(o, 'process_timeout', false);

		o = s.option(form.Value, 'allowed_commands', _('Allowed Shell Commands'),
			_('Space separated whitelist for shell execution (leave empty to disable).'));
		o.placeholder = 'date uptime';
		o.rmempty = true;

		var cloud_acl_options = [
			['cloud_allow_file_read', _('Allow MPU file reads'), _('Accept FileTransferService/FetchFromLinux requests from the MPU filesystem.')],
			['cloud_allow_file_write', _('Allow MPU file writes'), _('Accept FileTransferService/PushToLinux requests to write MPU files.')],
			['cloud_allow_file_remove', _('Allow MPU file deletes'), _('Accept FileSystemService/Remove requests to delete MPU files.')],
			['cloud_allow_datastore_get', _('Allow datastore get'), _('Allow clients to read key/value pairs via DataStoreService/Get.')],
			['cloud_allow_datastore_put', _('Allow datastore put'), _('Allow clients to modify key/value pairs via DataStoreService/Put.')],
			['cloud_allow_mailbox_read', _('Allow mailbox read'), _('Permit MailboxService/Read requests from the MCU mailbox.')],
			['cloud_allow_mailbox_write', _('Allow mailbox write'), _('Permit MailboxService/Push writes into the MCU mailbox queue.')],
			['cloud_allow_shell_run_async', _('Allow shell run_async'), _('Allow asynchronous shell execution via ProcessService/RunAsync.')],
			['cloud_allow_shell_poll', _('Allow shell poll'), _('Allow polling of asynchronous shell jobs via ProcessService/Poll.')],
			['cloud_allow_shell_kill', _('Allow shell kill'), _('Allow terminating asynchronous shell jobs via ProcessService/Kill.')],
			['cloud_allow_console_input', _('Allow console input'), _('Permit ConsoleService/Write requests to reach the MCU console.')],
			['cloud_allow_digital_write', _('Allow digital write'), _('Allow GpioService/DigitalWrite requests to drive MCU digital pins.')],
			['cloud_allow_digital_read', _('Allow digital read'), _('Allow GpioService/DigitalRead requests to sample MCU digital pins.')],
			['cloud_allow_digital_mode', _('Allow digital mode'), _('Allow GpioService/SetPinMode requests to configure MCU pin modes.')],
			['cloud_allow_analog_write', _('Allow analog write'), _('Allow GpioService/AnalogWrite PWM requests to MCU pins.')],
			['cloud_allow_analog_read', _('Allow analog read'), _('Allow GpioService/AnalogRead ADC requests from MCU pins.')],
			['cloud_allow_system_version', _('Allow system version'), _('Allow SystemService/GetVersion requests.')],
			['cloud_allow_system_free_memory', _('Allow system free memory'), _('Allow SystemService/GetFreeMemory requests.')],
			['cloud_allow_system_bootloader', _('Allow system bootloader'), _('Allow SystemService/EnterBootloader requests to reboot the MCU into its bootloader.')],
			['cloud_allow_spi_begin', _('Allow SPI begin'), _('Allow SpiService/Begin requests to initialize the MCU SPI bus.')],
			['cloud_allow_spi_end', _('Allow SPI end'), _('Allow SpiService/End requests to release the MCU SPI bus.')],
			['cloud_allow_spi_transfer', _('Allow SPI transfer'), _('Allow SpiService/Transfer requests over the MCU SPI bus.')],
			['cloud_allow_spi_config', _('Allow SPI config'), _('Allow SpiService/SetConfig requests to configure MCU SPI parameters.')],
			['cloud_allow_clock_sync', _('Allow clock sync'), _('Allow ClockSyncService/Sync requests to synchronize MCU time.')],
			['cloud_allow_gpio_subscribe', _('Allow GPIO subscribe'), _('Allow GpioService/SubscribePins streaming subscriptions.')]
		];

		cloud_acl_options.forEach(function (opt) {
			// ADR-0007: cloud permissions are deny-by-default.
			o = s.option(form.Flag, opt[0], opt[1], opt[2]);
			o.rmempty = false;
			o.default = '0';
		});

		o = s.option(form.Value, 'serial_shared_secret', _('Serial Shared Secret'),
			_('Shared secret for serial authentication (BRIDGE_SERIAL_SHARED_SECRET). An empty secret is rejected unless "Allow insecure serial link" is enabled.'));
		o.password = true;
		o.rmempty = true;
		o.validate = function (section_id, value) {
			if (value && value !== '') return true;
			var opt = this.map.lookupOption('allow_insecure_link', section_id);
			var insecure = (opt && opt.length && opt[0].formvalue(section_id) === '1');
			if (insecure) return true;
			return _('Serial Shared Secret cannot be empty unless "Allow insecure serial link" is enabled.');
		};

		o = s.option(form.Flag, 'allow_insecure_link', _('Allow insecure serial link'),
			_('Permit an empty Serial Shared Secret. The MCU link is then neither authenticated nor encrypted and the Cloud transport is disabled. Leave this off.'));
		o.rmempty = false;
		o.default = '0';
		applySchemaDefault(o, 'allow_insecure_link', true);

		return m.render();
	}
});
