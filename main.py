import paho.mqtt.client as paho
import datetime
import json
import os
import time
import ssl
from pathlib import Path
from random import shuffle
import generate_names as gen
from config import GregLightsConfig

STATE_FILE = Path(__file__).parent / "cache" / "state.json"

epoch = datetime.datetime.utcfromtimestamp(0)


def unix_ts(dt):
	return (dt - epoch).total_seconds()


def json_serial(obj):
	"""JSON serializer for objects not serializable by default json code"""
	if isinstance(obj, (datetime.datetime, datetime.date)):
		return obj.isoformat()
	raise TypeError("Type %s not serializable" % type(obj))


class MQTTClient:
	"""Very simple MQTTClient for listening to names to be displayed on Grid"""
	def __init__(self, config: GregLightsConfig):
		self.config = config
		client = paho.Client(paho.CallbackAPIVersion.VERSION1)
		self.client = client
		#client.tls_set(ca_certs=config.ca_file, tls_version=ssl.PROTOCOL_TLSv1_2)
		client.on_connect = self._on_connect
		client.on_message = self._on_message
		self.status = "IDLE"
		self.birthday = ""
		self.namequeue = []
		self.namequeue_low = []
		self.namequeue_ready = []
		self.midnight_names = []
		self.reset_midnight_when_done = False
		client.message_callback_add("/christmas/personsName", self.on_name)
		client.message_callback_add("/christmas/personsNameFront", self.on_name_front)
		client.message_callback_add("/christmas/personsNameRemove", self.on_name_remove)
		client.message_callback_add("/christmas/personsNameLow", self.on_name_low)
		client.message_callback_add("/christmas/nameAction", self.on_action)
		client.message_callback_add("/christmas/nameBirthday", self.on_birthday)
		client.username_pw_set(config.username, config.password)
		client.connect(host=config.host, port=config.port)
		client.loop_start()
		self.load_state()

	def _on_connect(self, client, userdata, flags, rc):
		gen.logIt("Connected with result code " + str(rc))
		client.subscribe("/christmas/personsName", 2)
		client.subscribe("/christmas/personsNameFront", 2)
		client.subscribe("/christmas/personsNameRemove", 2)
		client.subscribe("/christmas/personsNameLow", 2)
		client.subscribe("/christmas/nameAction", 2)
		client.subscribe("/christmas/nameBirthday", 2)
		# Subscribing in on_connect() means that if we lose the connection and
		# reconnect then subscriptions will be renewed.

	def _on_message(self, client, userdata, msg):
		gen.logIt("Unhandled Topic: " + msg.topic)

	def save_state(self):
		state = {
			"namequeue": self.namequeue,
			"namequeue_low": self.namequeue_low,
			"namequeue_ready": self.namequeue_ready,
			"midnight_names": self.midnight_names,
			"status": self.status,
			"birthday": self.birthday,
		}
		tmp = STATE_FILE.with_suffix(".tmp")
		try:
			with open(tmp, 'w') as f:
				json.dump(state, f, default=json_serial)
			os.replace(tmp, STATE_FILE)
		except Exception as e:
			gen.logIt("ERROR: Failed to save state: " + str(e))

	def load_state(self):
		STATE_FILE.parent.mkdir(exist_ok=True)
		if not STATE_FILE.exists():
			gen.logIt("No state file found, starting fresh")
			return
		try:
			with open(STATE_FILE) as f:
				state = json.load(f)
			self.namequeue = state.get("namequeue", [])
			self.namequeue_low = state.get("namequeue_low", [])
			self.namequeue_ready = state.get("namequeue_ready", [])
			self.midnight_names = state.get("midnight_names", [])
			self.status = state.get("status", "IDLE")
			# Restarted part way through a render: nothing would finish it
			if self.status == "GENERATING":
				gen.logIt("Was rendering names when stopped; rendering them again")
				self.status = "PENDING"
			elif self.status == "GENERATING_MIDNIGHT":
				# The scheduler asks again if it is still before midnight
				gen.logIt("Was rendering midnight when stopped; back to IDLE")
				self.status = "IDLE"
			self.birthday = state.get("birthday", "")
			gen.logIt("Loaded state: " + str(len(self.namequeue)) + " queued, " +
				str(len(self.namequeue_low)) + " low, " +
				str(len(self.midnight_names)) + " midnight names")
		except Exception as e:
			gen.logIt("ERROR: Corrupt state file, deleting and starting fresh: " + str(e))
			try:
				STATE_FILE.unlink()
			except Exception:
				pass

	def publishQueue(self):
		full_queue = {}
		full_queue["ready"] = self.namequeue_ready
		full_queue["low"] = self.namequeue_low
		full_queue["normal"] = self.namequeue
		full_queue["status"] = self.status
		json_data = json.dumps(full_queue, default=json_serial)
		self.client.publish("/christmas/nameQueue", json_data)

	def publishNameBatch(self, names):
		"""Reports a rendered batch so stats can measure each name's wait."""
		batch = {
			"ts": unix_ts(datetime.datetime.utcnow()),
			"names": names,
		}
		self.client.publish("/christmas/nameBatch", json.dumps(batch, default=json_serial), 2)

	def insert_midnight_name(self, name):
		if name in self.midnight_names:
			gen.logIt('Name already in midnight queue')
		else:
			self.midnight_names.insert(0, name)
		if len(self.midnight_names) > 150:
			del self.midnight_names[150:]
		self.save_state()

	def on_birthday(self, client, userdata, msg):
		name = msg.payload.decode('UTF-8').upper()
		gen.logIt("Received Birthday " + msg.topic + " " + name)
		self.birthday = name
		self.save_state()

	def on_action(self, client, userdata, msg):
		action = msg.payload.decode('UTF-8').upper()
		gen.logIt("Received Action " + msg.topic + " " + action)
		if "GENERATE_MIDNIGHT" == action and self.status in ("GENERATING_MIDNIGHT", "READY_MIDNIGHT"):
			# The scheduler repeats the request in case one is lost
			gen.logIt("Midnight already " + self.status + ", ignoring " + action)
			return
		elif "GENERATE_MIDNIGHT" == action:
			self.status = "PENDING_MIDNIGHT"
			self.reset_midnight_when_done = False
		elif "RESET_MIDNIGHT" == action:
			# Left over from a rehearsal or the last midnight
			if self.status in ("PENDING_MIDNIGHT", "READY_MIDNIGHT"):
				self.status = "IDLE"
			elif self.status == "GENERATING_MIDNIGHT":
				gen.logIt("Midnight render still running; back to IDLE when it finishes")
				self.reset_midnight_when_done = True
			else:
				return
		elif "GENERATE" == action and "IDLE" == self.status:
			self.status = "PENDING"
		elif "RESET" == action and "READY_MIDNIGHT" == self.status:
			self.status = "IDLE"
		elif "RESET" == action and "READY" == self.status:
			self.status = "IDLE"
			self.namequeue_ready = []
		else:
			gen.logIt("ERROR: Invalid action " + msg.topic + " " + action + " while in state " + self.status)
		self.save_state()

	def on_name_front(self, client, userdata, msg):
		data = json.loads(msg.payload.decode('UTF-8'))
		gen.logIt("Received Name for Front " + msg.topic + " " + data['name'])
		self.namequeue.insert(0, data)
		self.insert_midnight_name(data['name'])  # insert_midnight_name calls save_state

	def on_name_remove(self, client, userdata, msg):
		data = json.loads(msg.payload.decode('UTF-8'))
		name = data['name']
		gen.logIt("Received Name for Remove " + msg.topic + " " + name)
		for i, obj in enumerate(self.namequeue):
			if obj['name'] == name:
				del self.namequeue[i]
				break
		for i, obj in enumerate(self.namequeue_low):
			if obj['name'] == name:
				del self.namequeue_low[i]
				break
		self.save_state()

	def on_name(self, client, userdata, msg):
		data = json.loads(msg.payload.decode('UTF-8'))
		name = data['name']
		self.insert_midnight_name(name)
		gen.logIt("Received Name " + msg.topic + " " + name)
		found = False
		for obj in self.namequeue:
			if obj['name'] == name:
				found = True
				break
		if found:
			gen.logIt('Name already in queue')
		else:
			self.namequeue.append(data)
			gen.logIt('Adding to queue, size: ' + str(len(self.namequeue)))
			self.save_state()

	def on_name_low(self, client, userdata, msg):
		data = json.loads(msg.payload.decode('UTF-8'))
		name = data['name']
		self.insert_midnight_name(name)
		gen.logIt("Received Name " + msg.topic + " " + name)
		found = False
		for obj in self.namequeue_low:
			if obj['name'] == name:
				found = True
				break
		if found:
			gen.logIt('Name already in queue')
		else:
			self.namequeue_low.append(data)
			gen.logIt('Adding to queue, size: ' + str(len(self.namequeue_low)))
			self.save_state()

	def getBirthday(self):
		return self.birthday

	def getStatus(self):
		return self.status

	def genBirthday(self):
		gen.generateBirthday(self.birthday, self.config.fpp_ips)
		self.birthday = ""
		self.save_state()

	def updateSong(self, midnight=False):
		gen.logIt("----------------------------")
		gen.logIt(datetime.datetime.now())
		gen.logIt('Queue size: ' + str(len(self.namequeue)))
		gen.logIt('Queue size Low: ' + str(len(self.namequeue_low)))
		gen.logIt("----------------------------")

		self.status = "GENERATING"
		if midnight:
			self.status = "GENERATING_MIDNIGHT"
		self.publishQueue()
		time.sleep(1)
		if midnight:
			self.midnight_names.sort()
			midnight_str = " ".join(self.midnight_names)
			gen.genereateMidnightXml(midnight_str)
		else:
			use_me = []
			use_me_names = []
			extra = self.config.base_names.copy()
			shuffle(extra)
			while len(use_me) < 13:
				if len(self.namequeue) > 0:
					obj = self.namequeue.pop(0)
					use_me.append(obj)
					use_me_names.append(obj['name'])
				elif len(self.namequeue_low) > 0:
					obj = self.namequeue_low.pop(0)
					use_me.append(obj)
					use_me_names.append(obj['name'])
				else:
					obj = {}
					obj['name'] = extra.pop(0)
					obj['ts'] = unix_ts(datetime.datetime.utcnow())
					obj['from'] = 'System'
					use_me.append(obj)
					use_me_names.append(obj['name'])
			gen.logIt("Genereating with " + str(use_me_names))
			self.namequeue_ready = use_me.copy()
			gen.genereateXml(use_me_names)
		gen.generateSeq(midnight)
		gen.sendSeq(midnight, self.config.fpp_ips)
		if not midnight:
			self.publishNameBatch(self.namequeue_ready)
		# Done
		self.status = "READY"
		if midnight:
			self.status = "READY_MIDNIGHT"
			if self.reset_midnight_when_done:
				self.reset_midnight_when_done = False
				self.status = "IDLE"
		self.save_state()
		gen.logIt("----------------------------")
		gen.logIt(datetime.datetime.now())
		gen.logIt("----------------------------")


if __name__ == "__main__":
	client = MQTTClient(GregLightsConfig())
	#client.updateSong()
	while True:
		time.sleep(2)
		if "PENDING" == client.getStatus():
			client.updateSong()
		if "PENDING_MIDNIGHT" == client.getStatus():
			client.updateSong(True)
		if "" != client.getBirthday():
			client.genBirthday()

		client.publishQueue()
