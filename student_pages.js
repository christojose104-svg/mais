const $ = id => document.getElementById(id);
const page = document.body.dataset.studentPage;

function showNotice(message, kind = 'error') {
  const notice = $('notice');
  notice.textContent = message;
  notice.className = `notice show ${kind}`;
}

function formatDate(value) {
  if (!value) return '—';
  const date = new Date(`${value}T12:00:00`);
  return Number.isNaN(date.getTime())
    ? String(value)
    : date.toLocaleDateString(undefined, {day: '2-digit', month: 'short', year: 'numeric'});
}

async function requestJson(url, options) {
  const response = await fetch(url, options);
  const result = await response.json();
  if (response.status === 401) {
    window.location.href = '/login';
    throw new Error('Please sign in again.');
  }
  if (!response.ok) throw new Error(result.message || 'The request could not be completed.');
  return result;
}

function renderRows(targetId, records, columns, emptyMessage) {
  const body = $(targetId);
  body.replaceChildren();
  if (!records.length) {
    const row = document.createElement('tr');
    const cell = document.createElement('td');
    cell.colSpan = columns.length;
    cell.className = 'empty';
    cell.textContent = emptyMessage;
    row.append(cell);
    body.append(row);
    return;
  }
  records.forEach(record => {
    const row = document.createElement('tr');
    columns.forEach(column => {
      const cell = document.createElement('td');
      const value = record[column.key];
      if (column.key === 'link' && value && /^https?:\/\//i.test(value)) {
        const link = document.createElement('a');
        link.href = value;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = 'Open resource';
        cell.append(link);
      } else {
        cell.textContent = value === null || value === undefined || value === ''
          ? '—'
          : String(value);
      }
      row.append(cell);
    });
    body.append(row);
  });
}

function renderEvents(records) {
  const container = $('eventCards');
  container.replaceChildren();
  $('eventCount').textContent = `${records.length} ${records.length === 1 ? 'event' : 'events'}`;
  if (!records.length) {
    const empty = document.createElement('article');
    empty.className = 'event-card event-card-empty';
    empty.textContent = 'No school events are scheduled yet.';
    container.append(empty);
    return;
  }

  records.forEach(event => {
    const card = document.createElement('article');
    const isSports = /sport|athletic|game|tournament/i.test(event.title || '');
    card.className = `event-card${isSports ? ' is-sports' : ''}`;

    const dateBadge = document.createElement('time');
    dateBadge.className = 'event-date-badge';
    dateBadge.dateTime = event.event_date || '';
    const date = event.event_date ? new Date(`${event.event_date}T12:00:00`) : null;
    const day = document.createElement('span');
    day.className = 'event-date-day';
    day.textContent = date && !Number.isNaN(date.getTime())
      ? String(date.getDate()).padStart(2, '0')
      : '—';
    const month = document.createElement('span');
    month.className = 'event-date-month';
    month.textContent = date && !Number.isNaN(date.getTime())
      ? date.toLocaleDateString(undefined, {month: 'short'})
      : 'DATE';
    dateBadge.append(day, month);

    const content = document.createElement('div');
    content.className = 'event-card-content';
    const type = document.createElement('span');
    type.className = 'event-type';
    type.textContent = isSports ? 'Sports & activities' : 'School event';
    const title = document.createElement('h3');
    title.textContent = event.title || 'School event';
    content.append(type, title);

    if (event.description) {
      const description = document.createElement('p');
      description.className = 'event-card-description';
      description.textContent = event.description;
      content.append(description);
    }

    if (event.location) {
      const location = document.createElement('div');
      location.className = 'event-card-location';
      location.setAttribute('aria-label', `Location: ${event.location}`);
      location.textContent = `⌖ ${event.location}`;
      content.append(location);
    }

    card.append(dateBadge, content);
    container.append(card);
  });
}

function canCancel(exam) {
  return new Date() <= new Date(`${exam.cancel}T23:59:59`)
    && new Date() < new Date(`${exam.date}T${exam.time}:00`);
}

async function loadRegistrations() {
  const exams = await requestJson('/api/exams');
  const registered = exams.filter(exam => exam.registered);
  $('registrationCount').textContent = `${registered.length} registered`;
  const body = $('registrationRows');
  body.replaceChildren();
  if (!registered.length) {
    const row = document.createElement('tr');
    row.innerHTML = '<td class="empty" colspan="6">You have no exam registrations yet.</td>';
    body.append(row);
    return;
  }
  registered.forEach(exam => {
    const row = document.createElement('tr');
    [exam.code, exam.name, formatDate(exam.date), exam.time, exam.location].forEach(value => {
      const cell = document.createElement('td');
      cell.textContent = value || '—';
      row.append(cell);
    });
    const action = document.createElement('td');
    const button = document.createElement('button');
    button.className = 'secondary';
    button.type = 'button';
    button.textContent = 'Cancel';
    button.disabled = !canCancel(exam);
    button.title = button.disabled ? 'Cancellation deadline has passed' : '';
    button.addEventListener('click', async () => {
      if (!canCancel(exam) || !confirm(`Cancel your registration for ${exam.code} — ${exam.name}?`)) return;
      button.disabled = true;
      try {
        const result = await requestJson(`/api/registrations/${encodeURIComponent(exam.code)}`, {method: 'DELETE'});
        showNotice(result.message || 'Registration cancelled.', 'success');
        await loadRegistrations();
      } catch (error) {
        showNotice(error.message);
        button.disabled = false;
      }
    });
    action.append(button);
    row.append(action);
    body.append(row);
  });
}

async function loadMessages() {
  const [teachers, messages] = await Promise.all([
    requestJson('/api/student/teachers'),
    requestJson('/api/student/messages')
  ]);
  const select = $('messageTeacher');
  select.replaceChildren(new Option('Choose a teacher', ''));
  teachers.forEach(teacher => {
    const option = new Option(
      `${teacher.name}${teacher.subject ? ` · ${teacher.subject}` : ''}`,
      teacher.username
    );
    option.dataset.subject = teacher.subject || '';
    select.add(option);
  });
  renderRows('messageRows', messages, [
    {key: 'teacher_name'}, {key: 'subject'}, {key: 'message'},
    {key: 'reply'}, {key: 'created_at'}
  ], 'You have not sent any messages yet.');
}

function bindMessageForm() {
  $('messageTeacher').addEventListener('change', event => {
    const subject = event.currentTarget.selectedOptions[0]?.dataset.subject;
    if (subject) $('messageSubject').value = subject;
  });
  $('messageForm').addEventListener('submit', async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      const result = await requestJson('/api/student/messages', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          teacher_username: $('messageTeacher').value,
          subject: $('messageSubject').value.trim(),
          message: $('messageBody').value.trim()
        })
      });
      form.reset();
      showNotice(result.message || 'Message sent to teacher.', 'success');
      await loadMessages();
    } catch (error) {
      showNotice(error.message);
    } finally {
      button.disabled = false;
    }
  });
  $('refreshMessages').addEventListener('click', () => {
    loadMessages().catch(error => showNotice(error.message));
  });
}

async function loadComplaints() {
  const [complaints, support, subjects] = await Promise.all([
    requestJson('/api/student/complaints'),
    requestJson('/api/student/support-info'),
    requestJson('/api/student/subjects')
  ]);
  $('supportContact').textContent = support.support_email
    ? `For additional help, contact ${support.support_email} · ${support.institution_name}.`
    : `Submit a request below to contact ${support.institution_name} support.`;
  const subjectSelect = $('complaintSubject');
  subjectSelect.replaceChildren(new Option('Choose a subject', ''));
  subjects.forEach(subject => subjectSelect.add(new Option(subject, subject)));
  renderRows('complaintRows', complaints, [
    {key: 'category'}, {key: 'subject'}, {key: 'message'},
    {key: 'status'}, {key: 'admin_reply'}, {key: 'created_at'}
  ], 'You have not submitted any support requests.');
}

function bindComplaintForm() {
  $('complaintForm').addEventListener('submit', async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      const result = await requestJson('/api/student/complaints', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          category: $('complaintCategory').value,
          subject: $('complaintSubject').value.trim(),
          message: $('complaintMessage').value.trim()
        })
      });
      form.reset();
      showNotice(result.message || 'Your support request has been submitted.', 'success');
      await loadComplaints();
    } catch (error) {
      showNotice(error.message);
    } finally {
      button.disabled = false;
    }
  });
}

function loadAccount(student) {
  $('profileName').value = student.name || '';
  $('profileEmail').value = student.email || '';
  $('profileCourse').value = student.course || '';
  $('profileId').value = student.student_id || '';
}

function bindAccountForms() {
  $('profileForm').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      const name = $('profileName').value.trim();
      const result = await requestJson('/api/profile', {
        method: 'PUT',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          name,
          email: $('profileEmail').value.trim()
        })
      });
      $('userLabel').textContent = name;
      $('avatar').textContent = name.split(/\s+/).map(part => part[0]).join('').slice(0, 2).toUpperCase();
      showNotice(result.message || 'Profile updated.', 'success');
    } catch (error) {
      showNotice(error.message);
    } finally {
      button.disabled = false;
    }
  });
  $('passwordForm').addEventListener('submit', async event => {
    event.preventDefault();
    if ($('newPassword').value !== $('confirmPassword').value) {
      showNotice('The new passwords do not match.');
      return;
    }
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      const result = await requestJson('/api/student/password', {
        method: 'PUT',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          current_password: $('currentPassword').value,
          new_password: $('newPassword').value
        })
      });
      form.reset();
      showNotice(result.message || 'Password updated.', 'success');
    } catch (error) {
      showNotice(error.message);
    } finally {
      button.disabled = false;
    }
  });
}

async function initialize() {
  try {
    const student = await requestJson('/api/me');
    $('userLabel').textContent = student.name || 'Student';
    $('avatar').textContent = (student.name || 'ST').split(/\s+/).map(part => part[0]).join('').slice(0, 2).toUpperCase();
    if (page === 'registrations') await loadRegistrations();
    if (page === 'assignments') {
      const records = await requestJson('/api/student/assignments');
      renderRows('assignmentRows', records, [
        {key: 'title'}, {key: 'subject'}, {key: 'due_date'},
        {key: 'teacher_name'}, {key: 'description'}
      ], 'No assignments have been shared yet.');
    }
    if (page === 'results') {
      const records = await requestJson('/api/student/results');
      renderRows('resultRows', records, [
        {key: 'exam_name'}, {key: 'exam_code'}, {key: 'exam_date'},
        {key: 'score'}, {key: 'grade'}, {key: 'remarks'}, {key: 'updated_at'}
      ], 'Your examination results will appear here when published.');
    }
    if (page === 'materials') {
      const records = await requestJson('/api/student/materials');
      renderRows('materialRows', records, [
        {key: 'title'}, {key: 'subject'}, {key: 'description'},
        {key: 'teacher_name'}, {key: 'link'}
      ], 'No study materials have been shared yet.');
    }
    if (page === 'events') {
      const records = await requestJson('/api/events');
      renderEvents(records);
    }
    if (page === 'messages') {
      bindMessageForm();
      await loadMessages();
    }
    if (page === 'complaints') {
      bindComplaintForm();
      await loadComplaints();
    }
    if (page === 'account') {
      bindAccountForms();
      loadAccount(student);
    }
  } catch (error) {
    if (error.message !== 'Please sign in again.') showNotice(error.message);
  }
}

$('logoutButton').addEventListener('click', async () => {
  try {
    await requestJson('/api/logout', {method: 'POST'});
    window.location.href = '/login';
  } catch (error) {
    showNotice(error.message);
  }
});

initialize();
