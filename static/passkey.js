(() => {
  'use strict';
  const form = document.querySelector('#webauthn');
  const button = document.querySelector('#continue');
  const error = document.querySelector('#error');
  const register = form.dataset.stage === 'enroll';
  const b64 = data => btoa(String.fromCharCode(...new Uint8Array(data))).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');
  const bytes = s => Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/')), c => c.charCodeAt(0));
  button.addEventListener('click', async () => {
    button.disabled = true;
    error.hidden = true;
    try {
      const opts = JSON.parse(form.dataset.options);
      opts.challenge = bytes(opts.challenge);
      if (register) opts.user.id = bytes(opts.user.id);
      for (const c of [...(opts.allowCredentials || []), ...(opts.excludeCredentials || [])]) c.id = bytes(c.id);
      const key = register ? await navigator.credentials.create({publicKey:opts}) : await navigator.credentials.get({publicKey:opts});
      const result = { id:key.id, rawId:b64(key.rawId),type:key.type, response:{} };
      for (const prop of ['clientDataJSON','attestationObject','authenticatorData','signature','userHandle']) {
        if (key.response[prop]) result.response[prop] = b64(key.response[prop]);
      }
      form.elements.credential.value = JSON.stringify(result);
      form.requestSubmit();
    } catch {
      error.textContent = 'The browser could not finish verification. Try your registered device or restart sign-in.';
      error.hidden = false;
      button.disabled = false;
    }
  });
})();
