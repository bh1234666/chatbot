"""Closed 5.1.1 production Generic lifecycle contracts over native owners."""
import re
from copy import deepcopy

ROUTES=(
 ('API-400','GET','/api/capability-plugins'),
 ('API-401','POST','/api/capability-plugins:register'),
 ('API-402','GET','/api/capability-plugins/{plugin_id}/versions/{plugin_version}'),
 ('API-403','POST','/api/capability-plugins/{plugin_id}/versions/{plugin_version}:transition'),
 ('API-404','GET','/api/capability-catalog/snapshots/{snapshot_id}'),
 ('API-405','POST','/api/tasks/{task_id}/capability-view'),
 ('API-406','POST','/api/capability-invocations:validate'),
 ('API-407','POST','/api/capability-invocations:authorize'),
 ('API-408','POST','/api/capability-invocations'),
 ('API-409','GET','/api/capability-invocations/{invocation_id}'),
 ('API-410','GET','/api/capability-invocations/{invocation_id}/progress'),
 ('API-411','GET','/api/capability-invocations/{invocation_id}/receipts/{receipt_id}'),
 ('API-412','POST','/api/capability-invocations/{invocation_id}:cancel'),
 ('API-413','GET','/api/capability-invocations/{invocation_id}/errors'),
 ('API-414','GET','/api/capability-catalog/snapshots/{snapshot_id}/diff/{other_snapshot_id}'),
 ('API-415','POST','/api/capability-plugins/{plugin_id}/versions/{plugin_version}:configure'),
 ('API-416','POST','/api/capability-catalog/snapshots:publish'),
 ('API-417','GET','/api/capability-management/operations/{operation_id}'),
 ('API-418','POST','/api/capability-management/operations/{operation_id}:cancel'),
)


def manifest_schema():
    from src.domain.generic_capabilities.catalog import PluginManifestV2, PluginFingerprint, CapabilityDeclaration, CapabilitySchema
    text={'type':'string','minLength':1,'maxLength':500}
    def closed(fields,overrides=None):
        properties={key:deepcopy(text) for key in fields}
        properties.update(overrides or {})
        return {'type':'object','additionalProperties':False,'required':list(fields),'properties':properties}
    schema=closed(CapabilitySchema.__dataclass_fields__,{'document':{'type':'object'}})
    capability=closed(CapabilityDeclaration.__dataclass_fields__,{
        'input_schema':schema,'output_schema':schema,'parameter_schema':schema,
        'permission_requirements':{'type':'array','uniqueItems':True,'items':text}})
    fingerprint=closed(PluginFingerprint.__dataclass_fields__,{
        'schema_hashes':{'type':'array','minItems':1,'uniqueItems':True,'items':text},
        'capability_identities':{'type':'array','minItems':1,'uniqueItems':True,'items':text}})
    return closed(PluginManifestV2.__dataclass_fields__,{
        'capabilities':{'type':'array','minItems':1,'items':capability},'fingerprint':fingerprint})


def lifecycle_contracts():
    ident={'type':'string','minLength':1,'maxLength':200}
    integer={'type':'integer','minimum':0}
    validations={'capability_id':ident,'arguments':{'type':'object'},'capability_version':ident,
                 'input_schema_hash':ident,'conversation_id':ident,'project_id':ident,'workspace_scope':ident,
                 'plugin_id':ident,'plugin_version':ident,'plugin_fingerprint':manifest_schema()['properties']['fingerprint']}
    inputs={
      'API-401':(['capability_id','producer_id','expected_version'],{'capability_id':ident,'producer_id':ident,'expected_version':integer,'input_schema':{'type':'object'},'description':{'type':'string','maxLength':4000}}),
      'API-403':(['expected_version','target_state'],{'expected_version':integer,'target_state':{'enum':['ENABLED','DISABLED']}}),
      'API-405':(['snapshot_id'],{'snapshot_id':ident}),
      'API-406':(['capability_id','arguments'],validations),
      'API-407':(['capability_id','arguments'],validations),
      'API-408':(['capability_id','arguments'],validations),
      'API-412':([] ,{'reason':{'type':'string','maxLength':500},
          'expected_invocation_revision':integer,'cancellation_watermark':integer}),
      'API-415':(['expected_version','provider_config'],{'expected_version':integer,'provider_config':{'type':'object','additionalProperties':False,'required':['endpoint_id','expected_endpoint_version'],'properties':{'endpoint_id':ident,'expected_endpoint_version':integer}}}),
      'API-416':([] ,{'member_set_hash':ident,'expected_catalog_revision':ident}),
      'API-418':([] ,{'reason':{'type':'string','maxLength':500}}),
    }
    rows=[]
    for api,method,path in ROUTES:
        headers=[{'name':'X-Contract-Version','required':True,'schema':{'const':'1.0'}}]
        request={'headers':headers,'path':[{'name':name,'required':True,'schema':ident} for name in re.findall(r'\{([^}]+)\}',path)],
                 'query':[],'body':None,'additional_headers':False,'additional_path_parameters':False,'additional_query_parameters':False}
        if method=='POST':
            headers.append({'name':'X-CSRF-Token','required':True,'schema':{'type':'string','minLength':16}})
            required,properties=inputs[api]
            request['body']={'content_type':'application/json','schema':{'type':'object','additionalProperties':False,'required':['request_id','input'],
              'properties':{'request_id':{'type':'string','format':'uuid'},'input':{'type':'object','additionalProperties':False,'required':required,'properties':properties}}}}
        if api=='API-401':
            native=request['body']['schema']['properties']['input']
            request['body']['schema']['properties']['input']={'oneOf':[native,{
                'type':'object','additionalProperties':False,'required':['manifest','expected_catalog_revision'],
                'properties':{'manifest':manifest_schema(),'expected_catalog_revision':ident}}]}
        if api=='API-403':
            native=request['body']['schema']['properties']['input']
            request['body']['schema']['properties']['input']={'oneOf':[native,{
                'type':'object','additionalProperties':False,'required':['expected_revision','target_state'],
                'properties':{'expected_revision':{'type':'integer','minimum':1},'target_state':{'enum':[
                    'VALIDATED','ENABLED','READY','DEGRADED','UNAVAILABLE','DISABLED','RETIRED']}}}]}
        if api=='API-415':
            native=request['body']['schema']['properties']['input']
            request['body']['schema']['properties']['input']={'oneOf':[native,{
                'type':'object','additionalProperties':False,'required':['expected_lifecycle_revision','configuration'],
                'properties':{'expected_lifecycle_revision':{'type':'integer','minimum':1},'configuration':{
                    'oneOf':[{'type':'object','additionalProperties':False,'properties':{'max_expression_chars':{'type':'integer','minimum':1,'maximum':200}},'required':[]},
                        {'type':'object','additionalProperties':False,'required':['replacement_plugin_version','endpoint_pin'],
                         'properties':{'replacement_plugin_version':ident,'endpoint_pin':{
                             'type':'object','additionalProperties':False,
                             'required':['endpoint_id','endpoint_version','configuration_hash','address_hash','secret_reference_set_hash'],
                             'properties':{'endpoint_id':ident,'endpoint_version':{'type':'integer','minimum':1},
                                 'configuration_hash':ident,'address_hash':ident,'secret_reference_set_hash':ident}}}}]}}}]}
        rows.append({'contract_id':api,'method':method,'path':path,'permission':'AUTHENTICATED','request':deepcopy(request),
          'response':{'status':202 if api=='API-408' else 200,'content_type':'application/json','schema':{'type':'object','additionalProperties':False,'required':['contract_version','request_id','data'],
             'properties':{'contract_version':{'const':'1.0'},'request_id':{'type':'string'},'data':{'type':'object'}}}},
          'errors':[{'status':status,'code':code} for status,code in ((401,'AUTH_REQUIRED'),(403,'FORBIDDEN'),(403,'CSRF_INVALID'),(404,'NOT_FOUND'),(409,'VERSION_CONFLICT'),(409,'IDEMPOTENCY_CONFLICT'),(409,'IDEMPOTENCY_OUTCOME_UNKNOWN'),(422,'VALIDATION_ERROR'),(503,'DEPENDENCY_UNAVAILABLE'))],
          'transaction':'Original tool lifecycle, Runtime task admission and Store domain-event projection',
          'semantics':'Native producer factory lifecycle and admitted Runtime capability work; no synthetic execution grants or completion'})
    return rows
