// McuBridge LuCI API controller for pin operations
import * as ubus from 'ubus';

return {
	action_pin: function(pin) {
		http.prepare_content('application/json; charset=UTF-8');

		if (http.getenv('REQUEST_METHOD') != 'POST') {
			http.status(405, 'Method Not Allowed');
			http.write_json({ status: 'error', message: 'Method not allowed' });
			return;
		}

		if (type(pin) != 'string' || !match(pin, /^[0-9]+$/)) {
			http.status(400, 'Bad Request');
			http.write_json({ status: 'error', message: 'Invalid pin' });
			return;
		}
		let p = +pin;
		if (p < 0 || p > 100) {
			http.status(400, 'Bad Request');
			http.write_json({ status: 'error', message: 'Pin out of range' });
			return;
		}

		let body = http.content();
		let parsed;
		try {
			parsed = json(body);
		} catch (e) {
			http.status(400, 'Bad Request');
			http.write_json({ status: 'error', message: 'Invalid JSON payload' });
			return;
		}
		if (type(parsed) != 'object' || type(parsed.state) != 'string') {
			http.status(400, 'Bad Request');
			http.write_json({ status: 'error', message: 'Missing or invalid state' });
			return;
		}

		let rawState = uc(parsed.state);
		if (!(rawState in ['ON', 'OFF', 'HIGH', 'LOW', '1', '0'])) {
			http.status(400, 'Bad Request');
			http.write_json({ status: 'error', message: 'Invalid state' });
			return;
		}
		let val = (rawState == 'ON' || rawState == 'HIGH' || rawState == '1') ? 'ON' : 'OFF';
		let intVal = (val == 'ON') ? 1 : 0;

		let u = ubus.connect();
		if (!u) {
			http.status(503, 'Service Unavailable');
			http.write_json({ status: 'error', message: 'UBUS unavailable' });
			return;
		}
		let res = u.call('mcubridge', 'digital_write', { pin: p, value: intVal });
		u.disconnect();
		if (!res || res.status != 'accepted') {
			http.status(503, 'Service Unavailable');
			http.write_json({ status: 'error', message: 'Pin write rejected by daemon' });
			return;
		}

		http.write_json({
			status: 'accepted',
			state: val,
			data: {
				pin: p,
				state: val
			}
		});
	}
};
