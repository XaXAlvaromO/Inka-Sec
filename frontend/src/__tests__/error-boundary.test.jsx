// La "red de seguridad" que evita que un error de una sola sección tumbe toda la app:
// atrapa el error (el detalle solo va a la consola, nunca a la pantalla) y deja volver
// al inicio o recargar.
import { useState } from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ErrorBoundary } from '../App';

function Boom({ shouldThrow }) {
  if (shouldThrow) throw new Error('No se pudo leer data.ejemplo (prueba)');
  return <p>Todo bien</p>;
}

// Como en la app real: "Volver al inicio" no arregla el error por sí solo, solo le pide
// al padre que cambie la vista; si el padre ya no manda el contenido que fallaba, la
// sección siguiente se muestra con normalidad.
function Wrapper() {
  const [broken, setBroken] = useState(true);
  return <ErrorBoundary onReset={() => setBroken(false)}><Boom shouldThrow={broken}/></ErrorBoundary>;
}

describe('ErrorBoundary', () => {
  let consoleError;
  beforeEach(() => { consoleError = vi.spyOn(console, 'error').mockImplementation(() => {}); });
  afterEach(() => { consoleError.mockRestore(); });

  it('muestra el aviso cuando un hijo falla al renderizar, sin exponer el detalle técnico en pantalla', async () => {
    render(<ErrorBoundary><Boom shouldThrow/></ErrorBoundary>);
    expect(await screen.findByText('No pudimos mostrar esta sección')).toBeInTheDocument();
    expect(screen.queryByText('No se pudo leer data.ejemplo (prueba)')).not.toBeInTheDocument();
    expect(screen.queryByText('Detalle técnico')).not.toBeInTheDocument();
  });

  it('"Volver al inicio" deja reintentar sin recargar la página', async () => {
    render(<Wrapper/>);
    await screen.findByText('No pudimos mostrar esta sección');
    await userEvent.click(screen.getByRole('button', { name: 'Volver al inicio' }));
    expect(await screen.findByText('Todo bien')).toBeInTheDocument();
  });

  it('sin onReset solo ofrece recargar la página', async () => {
    const reload = vi.fn();
    const { location } = window;
    delete window.location;
    window.location = { ...location, reload };
    render(<ErrorBoundary><Boom shouldThrow/></ErrorBoundary>);
    await screen.findByText('No pudimos mostrar esta sección');
    expect(screen.queryByRole('button', { name: 'Volver al inicio' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Recargar' }));
    expect(reload).toHaveBeenCalledTimes(1);
    window.location = location;
  });
});
