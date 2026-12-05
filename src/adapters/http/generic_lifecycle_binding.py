"""Bind the 19 production Generic routes to existing owners and closed mutation fences."""
from fastapi import Request
from backend.domain import DomainFault
from .generic_lifecycle_contracts import ROUTES


def bind_native_generic_lifecycle(app, service, *, current_principal, json_body,
                                  enforce_csrf, success, closed_mutation_once):
    def handler(api_id, method):
        async def endpoint(request: Request):
            principal=current_principal(request.cookies.get('afv2_session'))
            path=dict(request.path_params)
            if method=='GET':
                return success(service.handle(api_id,principal,path,{},''))
            enforce_csrf(request,principal)
            command=await json_body(request)
            if (type(command) is not dict or set(command)!={'request_id','input'}
                    or type(command.get('input')) is not dict or not command.get('request_id')):
                raise DomainFault(422,'VALIDATION_ERROR','validation','Closed request_id/input command is required')
            if api_id in ('API-401','API-403','API-415','API-416','API-418'):
                service.authorize_management(principal)
            if api_id=='API-412':
                # Replayed cancellation receipts still require current account access.
                service._read_invocation(principal,path['invocation_id'])
            replay_command=command
            if api_id=='API-408':
                replay_command={**command,'selected_account_id':service._local_owner(principal).selected_account_id(principal)}
            mutation_once=service.cancel_mutation_once if api_id=='API-412' else closed_mutation_once
            result,_=mutation_once(principal,api_id+':'+request.url.path,
                command['request_id'],replay_command,
                lambda:service.handle(api_id,principal,path,command['input'],command['request_id']))
            return success(result,status_code=202 if api_id=='API-408' else 200)
        endpoint.__name__='native_generic_'+api_id.lower().replace('-','_')
        return endpoint
    for api_id,method,path in ROUTES:
        app.add_api_route(path,handler(api_id,method),methods=[method],
                          status_code=202 if api_id=='API-408' else 200)
